"""Auto-switch engine: poll usage, switch accounts before they hit rate limits.

``AutoSwitchEngine`` is UI-agnostic — no printing, no argparse, no TUI
imports. It composes a :class:`ClaudeAccountSwitcher`, evaluates a threshold
policy each :meth:`~AutoSwitchEngine.tick`, and reports everything through
typed events handed to an ``on_event`` callback; the CLI renders them as
human lines or JSONL, and any future frontend (TUI dashboard, menubar) can
consume the same stream.

Policy in one paragraph: when ANY configured gate (the 5h window, the
weekly window, or a named model's weekly window such as Fable) reaches its
own threshold, switch to the candidate with the most room before its next
gate. Unset per-gate thresholds inherit ``settings.threshold``, so with no
overrides this is the historical rule — the higher of the 5h/7d
utilizations crossing that one number. The switch is proactive, so the old
account is still valid while a running Claude Code picks the new one up
(this is what makes the macOS ~30s Keychain cache latency harmless).
Candidates must sit ``hysteresis_pct`` below every gate so two accounts
hovering at the line never ping-pong, and a ``cooldown_seconds`` floor
bounds the switch rate (bypassed only when the active account is hard at
its limit). Before
activation the target's token is *freshened* (refreshed if it expires within
10 minutes — twice Claude Code's refresh buffer, so a running Claude Code's
under-lock re-read sees a fresh token and aborts its own refresh); a target
whose refresh token is dead gets quarantined instead of activated. When the
active account's own usage becomes unreadable for ``unhealthy_ticks``
consecutive ticks, the engine fails over to any healthy candidate. When it is
a 429 that keeps the active account's usage from being refreshed, the engine
instead leaves only for an account it has just measured with room to spare
(``_active_reading_blind``).

Cooldown and quarantine persist in ``<backup_root>/autoswitch_state.json``
(so cron-driven ``cswap auto --once`` ticks behave across processes), mutated
read-modify-write under a dedicated file lock.
"""

from __future__ import annotations

import enum
import logging
import math
import os
import random
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import ClassVar

from ccswap import oauth, poll_policy
from ccswap.exceptions import ClaudeSwitchError, TargetSlotError, LockError
from ccswap.json_output import (
    SCHEMA_VERSION,
    USAGE_NO_CREDENTIALS,
    USAGE_RELOGIN_REQUIRED,
    USAGE_TOKEN_EXPIRED,
)
from ccswap.fsutil import read_json_dict
from ccswap.locking import FileLock
from ccswap.models import get_timestamp
from ccswap.notify import EventNotifier
from ccswap.quota_display import QuotaDirection, QuotaDisplay
from ccswap.poll_policy import (
    ESCALATION_MARGIN_PCT,
    RESET_SLACK_S,
    binding_pct,
    weekly_capped,
)
from ccswap.settings import (
    AutoSwitchSettings,
    GateThresholds,
    atomic_write_json,
    effective_model_names,
    gate_thresholds,
    load_usage_settings,
    log_unrecognized_keys,
    parse_window_selection,
    weekly_cap_map,
)
from ccswap.switcher import ClaudeAccountSwitcher
from ccswap.usage_store import (
    STALE_OK_S,
    UsageEntry,
    due_candidate,
    plan_oversleeps_interval,
)

STATE_FILENAME = "autoswitch_state.json"
STATE_SCHEMA_VERSION = 1

_logger = logging.getLogger("ccswap")

# Systemic freshen refusals, MOST ACTIONABLE FIRST. Deterministic conditions
# that every candidate hits identically, so the tick reports one of them —
# and the order decides which, because reporting the wrong one is how a cause
# needing a human hides behind one that clears itself. store-unmirrored and
# invalid_client stay until somebody unsets an env var or fixes a client
# registration, and stash-unreadable until they unlock a keychain, fix a mode,
# or purge the row; session-unreadable needs access restored to the records.
# consume-busy is gone by the next pass. Unreadable state is per-SLOT, which
# costs nothing here: this message is only emitted when NO candidate freshened,
# so naming the real cause of the only slot that had one beats "(network?)".
_SYSTEMIC_MESSAGES = {
    "store-unmirrored": "CLAUDE_SECURESTORAGE_CONFIG_DIR is set — unset it or "
                        "crun cswap from a normal shell",
    "invalid_client": "ccswap's OAuth client was rejected — systemic, not this "
                      "account",
    "stash-unreadable": "a stashed successor is unreadable — unlock the "
                        "keychain or fix the file, then retry; "
                        "`ccswap unclaimed` inspects it",
    "session-unreadable": "session state could not be read. Restore access "
                          "and retry",
    "consume-busy": "canother cswap surface holds the slot — retries next pass",
}
# Insertion order IS the precedence order, so the remedy and its rank cannot
# drift apart.
_SYSTEMIC_STATUSES = tuple(_SYSTEMIC_MESSAGES)

# Freshen targets whose access token expires within this window: twice Claude
# Code's own 5-minute refresh buffer, so its post-lock "abort refresh if not
# expired" re-read holds with margin after our swap.
FRESHEN_BUFFER_MS = 10 * 60 * 1000

# Sleep caps around a known quota reset (RESET_SLACK_S lives in poll_policy
# with the rest of the cadence numbers). Recheck at the exhausted-account poll
# cadence: providers can grant quota before the previously reported reset, and
# a long engine sleep must not suppress the fetch that discovers it.
MAX_SLEEP_S = poll_policy.EXHAUSTED_INTERVAL_S
NO_RESET_FALLBACK_S = 300.0

# Idle-hold cap (elapsed, not ticks — the hold itself slows the cadence to
# NO_RESET_FALLBACK_S): an owned-and-expired token normally means Claude Code
# is idle and will self-heal on next use, but a *dead* refresh token with an
# active user would look identical forever, so after this long the engine
# falls back to normal unhealthy counting.
IDLE_HOLD_MAX_S = 30 * 60.0

# How long an identity lookup that settled nothing for a set-aside login waits
# before the same token is sent again.
PROFILE_RETRY_S = 10 * 60.0

# Anti-flap margin for the every-account-above-threshold escape, measured on
# the axis that escape ranks by: a target must come back at least this much
# sooner than the account we are leaving. Five minutes is comfortably longer
# than one poll cycle, so two accounts whose windows roll over close together
# cannot trade places on measurement jitter — the reverse move never clears
# the margin. The percentage-point hysteresis is unmeetable in this state by
# construction (everything is within a few points of its limit), which is why
# it needs its own unit rather than a reused one.
RECOVERY_HYSTERESIS_S = 300.0

# Horizon past which a sooner reset stops being worth real headroom. The escape
# above was measured on minutes-scale resets; days-scale is the opposite trade,
# since neither account returns within the session. 4h keeps most of a 5-hour
# cycle on the recovery ranking: a 5h window can be up to 5h from resetting, so
# a peer bound by one that is 4h-5h out falls back to headroom ranking instead.
# Deliberately the conservative side of that boundary -- ranking by headroom
# where the reset is still an hour away costs at most one extra move, while a
# wider horizon would rank by a reset the session may never see.
RECOVERY_HORIZON_S = 4 * 3600.0

# Anti-flap margin on the headroom axis, as a RATIO rather than percentage
# points: strictly-more is no margin at all — one point moves the engine, the
# target burns it back, and it ping-pongs. A ratio makes the move one-way.
HORIZON_HEADROOM_RATIO = 2.0

# The two anti-flap thresholds are both anchored to `active_headroom`, which
# leaves a band where a peer is VISIBLE (the spent clause goes false, so the
# reset axis switches off) yet UNCHOOSABLE (it misses the margin). Measured,
# active 3.00 pts took a 0.10-pt peer over a 5.99-pt one, discarding 60x the
# runway; and inside the band monotonicity inverts, so adding headroom flips a
# move into a refusal.
#
# No single constant removes both ends — the two band widths sum to
# `active x HORIZON_HEADROOM_RATIO - SPENT_HEADROOM_PCT`, so shrinking one
# grows the other. Measured, not argued. The fix is in the ranking instead:
# `best_candidate_headroom` carries no floor, and margin failures are
# re-admitted through a one-way fallback used only when nothing else
# qualifies.

# Below this an account is spent, and headroom comparisons between two spent
# accounts compare noise (a point is under ten minutes of work, less than two
# poll intervals). When EVERY candidate is down here, rank by reset instead —
# sit where quota returns first, however far out — rather than parking on
# whichever account we happen to hold.
SPENT_HEADROOM_PCT = 3.0


def _recovery_is_useful(
    candidate_recovery_ts: float,
    active_recovery_ts: float,
    active_headroom: float,
    best_candidate_headroom: float,
    now: float,
) -> bool:
    """Rank THIS candidate by soonest reset, rather than by headroom?

    Two clauses, one place. Deciding it from four scattered gates left
    reachable holes in four of the sixteen combinations.

    Reset wins when everything worth having is spent — below
    ``SPENT_HEADROOM_PCT`` a headroom edge is under two poll intervals, so the
    only real question is which account returns first. Asked of the active and
    the BEST candidate, not of every account: an unknown headroom is not
    evidence of an empty one, and requiring all of them let a single sentinel
    row veto the check for everybody.

    It also wins when THIS candidate is back soon. Asked per candidate, not
    once on the active: an active bound by its weekly window sits days out
    while a peer's five-hour window returns in minutes.

    Past the horizon we rank by headroom, and when no candidate meets the ratio
    nobody qualifies — an active holding more quota than any peer can offer
    should keep the work.

    THE AXIS IS A PROPERTY OF THE PAIR, not of the candidate alone, and that
    is what stops the two guards leaking into each other. Each anti-flap gate
    is one-way on its OWN axis — hysteresis on recovery, a ratio on headroom —
    but a switch swaps which account is "active". Keying the choice on the
    candidate alone flipped the axis with it, so a pair straddling the horizon
    took one gate going out and the OTHER coming back, and neither guard ever
    saw both legs:

        acct 1   8 points, reset 109h out      acct 2   3 points, reset 3.5h out
        active=1 -> candidate inside  -> recovery: 3.5h < 109h      moves
        active=2 -> candidate outside -> headroom: 8 >= 3*2         moves back

    Measured: 47 credential rewrites over 3.9h on frozen inputs, ending only
    when the sooner reset landed. ``either side inside`` is symmetric under
    that swap, so the axis survives the move and the gate that permitted the
    outbound leg is the one asked about the return — where hysteresis refuses
    it, because the account we just left is now the distant one.

    Why EITHER and not BOTH: requiring both would refuse the #202 case this
    horizon exists to preserve — a weekly-bound active sitting days out while
    a peer's five-hour window returns in eight minutes. Measured across
    multiple ticks, both rules were checked against both shapes:

        rule    oscillating pair        #202 pair
        cand    moves, moves back       moves, moves back   (the bug)
        both    never moves             never moves         (breaks #202)
        either  moves, then holds       moves, then holds   (wanted)

    The #202 case oscillated on the original code too — its test ticks once,
    so it only ever observed the outbound leg.

    The step between the two axes is NOT monotone, and an earlier version of
    this docstring claimed it was ("0 inversions"). Re-swept directly over the
    predicate — active 1..12 pts against a peer walked 0.5..40 at 0.05, four
    reset shapes — a strictly-better peer does flip a move into a refusal, and
    every case sits on one point: `peer_h` crossing SPENT_HEADROOM_PCT, where
    the spent clause goes false and the axis changes underneath the comparison.

    That is the axis boundary, not a leak, and it is NOT reachable through
    `tick()`: the fallback at the bottom of the ranking loop re-admits exactly
    those candidates. A reviewer re-took the same sweep and got a different
    count from mine, which is the point — the count depends on the sweep's step
    and reset shapes, so it is stated as WHERE rather than HOW MANY.
    """
    if (
        active_headroom <= SPENT_HEADROOM_PCT
        and best_candidate_headroom <= SPENT_HEADROOM_PCT
    ):
        # The axis CAN change as the fleet burns, and that is not a leak:
        #
        #     out    active 2.0 / peer 4.0   headroom axis, 4.0 >= 2.0x2
        #     back   active 3.0 / peer 2.0   recovery  axis, 10h vs 80h
        #
        # Each leg is legitimate on the axis its own state selects, and the
        # transition is in the DATA rather than in the gates: constraining
        # either gate does not remove it.
        return True
    return (
        candidate_recovery_ts - now <= RECOVERY_HORIZON_S
        or active_recovery_ts - now <= RECOVERY_HORIZON_S
    )


# Adaptive scheduling: the baseline request volume is O(1) per tick — the
# active account plus ONE due candidate (stalest data first) — instead of
# every account in parallel, and the per-account cadence itself (movement,
# threshold distance, urgent mode, 429 recovery) lives in poll_policy, is
# persisted in the usage store by whichever collector fetched, and is shared
# by every surface. The engine escalates to a full candidate refresh only
# when a switch could actually be near: active utilization within
# ESCALATION_MARGIN_PCT of the threshold, or active usage unknown (failover
# needs fresh candidate data). The consume-first trigger can fire outside
# that escalation band; there it decides provisionally on the stored
# snapshot and escalates at commit time, when a switch would actually fire
# (the two-phase commit in _tick_inner).


def pct_label(value: float) -> str:
    """A percentage for display, as configured: 85.555555 stays itself
    (never a rounded "85.5556") and 99.9 never becomes a lying "100" the
    way ``.0f`` renders it. Ten significant digits still absorb IEEE float
    noise (~15th digit) in computed utilizations (100.0 - headroom).
    Displayed comparisons must format BOTH sides with this helper — mixing
    formatters can render an impossible "85.5556% < 85.555555%"."""
    return f"{value:.10g}"


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AutoSwitchEvent:
    """Base event. ``to_json()`` payloads are additive: consumers must ignore
    unknown ``event`` kinds and unknown fields."""

    kind: ClassVar[str] = "event"
    ts: str = field(default_factory=get_timestamp, kw_only=True)

    def _fields(self) -> dict:
        return {}

    def to_json(self) -> dict:
        return {
            "schemaVersion": SCHEMA_VERSION,
            "event": self.kind,
            "ts": self.ts,
            **self._fields(),
        }

    def human(self, mode: QuotaDisplay = QuotaDisplay()) -> str:  # pragma: no cover - overridden
        return self.kind

    @property
    def dedup_key(self) -> str | None:
        """What makes two sends of a repeating kind the same notification.

        None (the default) keys on the message with digits ignored. A kind
        whose message differs only in digits between distinct subjects (two
        accounts, say) returns its subject here so each is sent.
        """
        return None


@dataclass(frozen=True)
class WarmupEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "warmup"
    message: str

    def _fields(self) -> dict:
        return {"message": self.message}

    def human(self, mode: QuotaDisplay = QuotaDisplay()) -> str:
        return self.message


@dataclass(frozen=True)
class DaemonReloadEvent(AutoSwitchEvent):
    """Codex's background server was restarted (or failed to) for a reload an
    earlier switch had to skip because a Codex session was running."""

    kind: ClassVar[str] = "daemon-reload"
    outcome: str
    message: str

    def _fields(self) -> dict:
        return {"outcome": self.outcome, "message": self.message}

    def human(self, mode: QuotaDisplay = QuotaDisplay()) -> str:
        return self.message


@dataclass(frozen=True)
class WasteWarningEvent(AutoSwitchEvent):
    """A weekly window is about to reset with much of it still unused."""

    kind: ClassVar[str] = "waste-warning"
    account: dict  # account_ref shape
    hours_left: float
    unused_pct: float

    def _fields(self) -> dict:
        return {
            "account": self.account,
            "hoursLeft": round(self.hours_left, 1),
            "unusedPct": round(self.unused_pct),
        }

    def human(self, mode: QuotaDisplay | None = None) -> str:
        who = f"Account {self.account.get('number')}"
        if self.account.get("email"):
            who += f" ({self.account['email']})"
        hours = max(1, round(self.hours_left))
        reading = f"{round(self.unused_pct)}% unused" if mode is None else mode.label(100 - self.unused_pct)
        return f"{who} resets in {hours}h" + (f" with {reading}" if reading else " with quota to spare")


@dataclass(frozen=True)
class PollEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "poll"
    active: dict | None  # account_ref shape, or None
    headroom: dict[str, float | None]  # account number → headroom pct (None=unknown)
    threshold: float
    # account number → last fetch-error cause ("http-429", "timeout", ...) for
    # accounts whose usage is unknown this tick. Additive field.
    fetch_errors: dict[str, str] = field(default_factory=dict)
    # account number → ordered window label → utilization pct ("5h", "7d",
    # then scoped model display names). Additive field: the binding pct alone
    # (e.g. "89%") hides which window binds — #115 was reported off that
    # ambiguity.
    windows: dict[str, dict[str, float]] = field(default_factory=dict)

    def _fields(self) -> dict:
        fields = {
            "active": self.active,
            "headroomPct": self.headroom,
            "threshold": self.threshold,
        }
        if self.fetch_errors:
            fields["fetchErrors"] = self.fetch_errors
        if self.windows:
            fields["windowsPct"] = self.windows
        return fields

    def _describe(self, num: str, mode: QuotaDisplay) -> str:
        wins = self.windows.get(num)
        if wins:
            return " · ".join(f"{name} {mode.label(pct)}" for name, pct in wins.items())
        h = self.headroom.get(num)
        if h is not None:
            return mode.label(100 - h)
        err = self.fetch_errors.get(num)
        return f"? ({err})" if err else "?"

    def human(self, mode: QuotaDisplay = QuotaDisplay()) -> str:
        if self.active is None:
            return "poll: no active account"
        num = str(self.active.get("number"))
        account = f"Account-{num} ({self.active.get('email')})"
        h = self.headroom.get(num)
        if h is None:
            err = self.fetch_errors.get(num)
            reading = f"usage unknown ({err})" if err else "usage unknown"
        else:
            reading = mode.label(100 - h)
            if self.windows.get(num):
                reading += f" [{self._describe(num, mode)}]"
        account += f": {reading}"
        others = ", ".join(
            f"#{n}: {self._describe(n, mode)}" for n in self.headroom if n != num
        )
        threshold = mode.label(self.threshold, number_format=".10g")
        return f"{account} (switch at {threshold})" + (f" | others: {others}" if others else "")


@dataclass(frozen=True)
class SwitchEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "switch"
    # "proactive" | "at-limit" | "failover" | "consume-first" | "home"
    # | "active-stale" | "credit-fallback"
    trigger: str
    from_ref: dict | None
    to_ref: dict | None
    warnings: list[str] = field(default_factory=list)
    dry_run: bool = False

    def _fields(self) -> dict:
        return {
            "trigger": self.trigger,
            "from": self.from_ref,
            "to": self.to_ref,
            "warnings": self.warnings,
            "dryRun": self.dry_run,
        }

    def human(self, mode: QuotaDisplay = QuotaDisplay()) -> str:
        src = (
            f"Account-{self.from_ref.get('number')}" if self.from_ref else "(none)"
        )
        dst = (
            f"Account-{self.to_ref.get('number')} ({self.to_ref.get('email')})"
            if self.to_ref
            else "?"
        )
        prefix = "[dry-run] would switch" if self.dry_run else "Switched"
        line = f"{prefix} {src} -> {dst} ({self.trigger})"
        return ". ".join([line, *(warning.rstrip(".") for warning in self.warnings)])


@dataclass(frozen=True)
class NoSwitchEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "no-switch"
    reason: str
    detail: str = ""
    comparison: tuple[str, float, float] | None = field(default=None, kw_only=True, repr=False, compare=False)

    @classmethod
    def below_threshold(
        cls, window: str, used: float, gate: float, *, number_format: str = ".10g",
    ) -> "NoSwitchEvent":
        prefix = f"{window} " if window else ""
        detail = f"{prefix}{used:{number_format}}% < {gate:{number_format}}%"
        return cls(reason="below-threshold", detail=detail, comparison=(window, used, gate))

    def _fields(self) -> dict:
        return {"reason": self.reason, "detail": self.detail}

    def human(self, mode: QuotaDisplay = QuotaDisplay()) -> str:
        detail = self.detail
        if self.comparison and (mode.direction == QuotaDirection.REMAINING or mode.labels.includes("used")):
            window, used, gate = self.comparison
            reading = mode.label(used, number_format=".10g")
            detail = " ".join(filter(None, (window, reading)))
            detail += f", switch at {mode.switch_point(gate)}"
        return f"no switch: {self.reason}" + (f" ({detail})" if detail else "")


_BLOCKED_REASON_WORDS = {
    "no-candidates": "no other account is in rotation",
    "no-comparison": "no other account's usage can be read",
    "no-qualifying-candidate": "no other account has enough room to switch to",
    "no-viable-target": "no other account can be activated",
}

_CANDIDATE_STATUS_WORDS = {
    "skip-live-session": "is in use by a live session",
    "skip-unreadable-session": "has a session record that cannot be read",
    "skip-live-login": "is held by the live login",
    "identity-conflict": "holds a different account's login",
    "invalid_grant": "needs logging in again",
    "quarantined": "is quarantined",
    "api-key": "is an API-key account outside rotation",
    "usage-unknown": "has unreadable usage",
}


@dataclass(frozen=True)
class SwitchBlockedEvent(AutoSwitchEvent):
    """The active account is over its line and auto found nowhere to go.

    Sent beside the ``no-switch`` event of the same tick, which only logs.
    ``candidates`` holds one ``"#<number> <status>"`` per other account:
    a skip reason (such as ``skip-live-session``), ``quarantined``, ``api-key``,
    ``usage-unknown``, or its reading (``88%``).
    """

    kind: ClassVar[str] = "switch-blocked"
    active: dict  # account_ref shape
    used_pct: float | None
    gate: str  # window label of the gate that tripped; "" for the shared threshold
    gate_pct: float
    reason: str
    candidates: list[str] = field(default_factory=list)

    @property
    def dedup_key(self) -> str | None:
        return f"{self.active.get('number')}|{self.active.get('email')}"

    def _fields(self) -> dict:
        return {
            "active": self.active,
            "usedPct": self.used_pct,
            "gate": self.gate,
            "gatePct": self.gate_pct,
            "reason": self.reason,
            "candidates": self.candidates,
        }

    def human(self, mode: QuotaDisplay = QuotaDisplay()) -> str:
        who = f"Account-{self.active.get('number')}"
        if self.active.get("email"):
            who += f" ({self.active['email']})"
        reading = "usage unknown" if self.used_pct is None else f"{self.used_pct:.10g}%"
        gate = ", ".join(filter(None, (self.gate, f"switch at {self.gate_pct:.10g}%")))
        why = _BLOCKED_REASON_WORDS.get(self.reason, self.reason)
        peers = []
        for entry in self.candidates:
            number, _, status = entry.partition(" ")
            words = f"is at {status}" if status.endswith("%") else _CANDIDATE_STATUS_WORDS.get(status, status)
            peers.append(f"Account-{number.lstrip('#')} {words}")
        detail = f" ({'; '.join(peers)})" if peers else ""
        return f"{who} is at {reading} ({gate}) and cannot switch: {why}{detail}"


@dataclass(frozen=True)
class QuarantineEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "account-quarantined"
    number: str
    email: str
    reason: str

    def _fields(self) -> dict:
        return {"number": self.number, "email": self.email, "reason": self.reason}

    def human(self, mode: QuotaDisplay = QuotaDisplay()) -> str:
        return (
            f"Account-{self.number} ({self.email}) quarantined: {self.reason}. "
            f"Log in with it and run 'ccswap --add-account --slot {self.number}' "
            "to recover."
        )


@dataclass(frozen=True)
class UnquarantineEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "account-unquarantined"
    number: str
    email: str
    reason: str = "credentials-replaced"

    def _fields(self) -> dict:
        return {"number": self.number, "email": self.email, "reason": self.reason}

    def human(self, mode: QuotaDisplay = QuotaDisplay()) -> str:
        return f"Account-{self.number} ({self.email}) back in rotation ({self.reason})"


@dataclass(frozen=True)
class ReloginRequiredEvent(AutoSwitchEvent):
    """A managed Claude account has no usable login and needs sign-in.

    Sent on every tick while the account reports ``re-login needed`` or
    ``no credentials``; notify repeats it at most hourly per account.
    """

    kind: ClassVar[str] = "relogin-required"
    account: dict  # account_ref shape
    reason: str
    instruction: str

    @property
    def dedup_key(self) -> str | None:
        return f"{self.account.get('number')}|{self.account.get('email')}"

    def _fields(self) -> dict:
        return {
            "account": self.account,
            "reason": self.reason,
            "instruction": self.instruction,
        }

    def human(self, mode: QuotaDisplay = QuotaDisplay()) -> str:
        who = f"Account-{self.account.get('number')}"
        if self.account.get("email"):
            who += f" ({self.account['email']})"
        return f"{who}: {self.reason} — {self.instruction}"


@dataclass(frozen=True)
class AllExhaustedEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "all-exhausted"
    earliest_reset_at: str | None

    def _fields(self) -> dict:
        return {"earliestResetAt": self.earliest_reset_at}

    def human(self, mode: QuotaDisplay = QuotaDisplay()) -> str:
        if self.earliest_reset_at:
            return f"all accounts exhausted; earliest reset {self.earliest_reset_at}"
        return "all accounts exhausted; no reset time known"


@dataclass(frozen=True)
class SleepEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "sleep"
    seconds: float
    until: str

    def _fields(self) -> dict:
        return {"seconds": round(self.seconds, 1), "until": self.until}

    def human(self, mode: QuotaDisplay = QuotaDisplay()) -> str:
        return f"sleeping {self.seconds / 60:.0f}m (until {self.until})"


@dataclass(frozen=True)
class ErrorEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "error"
    message: str
    transient: bool = True

    def _fields(self) -> dict:
        return {"message": self.message, "transient": self.transient}

    def human(self, mode: QuotaDisplay = QuotaDisplay()) -> str:
        return f"error: {self.message}" + (" (will retry)" if self.transient else "")


@dataclass(frozen=True)
class SpendAlertEvent(AutoSwitchEvent):
    """Base for the extra usage spend alerts below; each subclass sets ``kind``."""

    account: dict
    used: float
    limit: float | None
    currency: str
    delta: float
    unlimited: bool = False

    def _fields(self) -> dict:
        return {
            "account": self.account,
            "used": round(self.used, 2),
            "limit": None if self.limit is None else round(self.limit, 2),
            "currency": self.currency,
            "delta": round(self.delta, 2),
            "unlimited": self.unlimited,
        }

    def human(self, mode: QuotaDisplay = QuotaDisplay()) -> str:
        who = f"Account-{self.account.get('number')}"
        if self.account.get("email"):
            who += f" ({self.account['email']})"
        sym = "$" if self.currency == "USD" else f"{self.currency} "
        cap = "unlimited" if self.unlimited or self.limit is None else f"{sym}{self.limit:,.2f} cap"
        if self.kind == "spend-active":
            return f"extra usage active on {who}: {sym}{self.used:,.2f} spent ({cap})"
        return (
            f"extra usage increased on {who}: +{sym}{self.delta:,.2f} "
            f"(total {sym}{self.used:,.2f}, {cap})"
        )


@dataclass(frozen=True)
class SpendActiveEvent(SpendAlertEvent):
    """Extra usage spend began on an account (0 -> >0)."""

    kind: ClassVar[str] = "spend-active"


@dataclass(frozen=True)
class SpendIncreaseEvent(SpendAlertEvent):
    """An account's extra usage spend rose by at least ``notify.spendStepUsd``."""

    kind: ClassVar[str] = "spend-increase"


@dataclass(frozen=True)
class ConfigWarningEvent(AutoSwitchEvent):
    """A configuration value is syntactically fine but provably inert (e.g.
    an ``autoswitch.model`` name no account reports). Not an error: the
    engine keeps running on the axes that do exist."""

    kind: ClassVar[str] = "config-warning"
    message: str

    def _fields(self) -> dict:
        return {"message": self.message}

    def human(self, mode: QuotaDisplay = QuotaDisplay()) -> str:
        return f"warning: {self.message}"


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------


class TickOutcome(enum.Enum):
    """Outcome of one evaluation tick; values double as --once exit codes."""

    SWITCHED = 0
    ERROR = 1
    NO_ACTION = 2
    BLOCKED = 3  # wanted to switch but no viable target / all exhausted


# Quarantine state persisted fingerprints from a local refresh-token-only
# helper; oauth.credential_fingerprint is identical for refresh-token creds.
# Setup-token quarantines stored None where the shared helper now yields a
# full-content hash — those release once on first recheck and re-quarantine on
# the next dead freshen (one harmless extra cycle, migration only).
_refresh_fingerprint = oauth.credential_fingerprint


def _window_pcts(
    usage: dict | None,
    models: tuple[str, ...] = (),
    account_windows: tuple[str, ...] = ("5h", "7d"),
) -> dict[str, float]:
    """Ordered window label → pct: "5h", "7d", then configured scoped names.

    Deliberately restricted to the windows the *decision* reads (same
    ``models``/``account_windows`` filter): showing an unconfigured scoped
    window, or the weekly window when ``autoswitch.windows`` ignores it, at
    100% next to a switch onto that account would look like a bug, when the
    engine correctly ignored it. Full per-model usage lives in ``cswap list``.
    """
    return {
        name: pct
        for name, pct, _ in oauth.relevant_windows(usage, models, account_windows)
    }


# Reset math moved to poll_policy with the cadence numbers; aliased for the
# engine's sleep scheduling and the test suite.
_limiting_reset_ts = poll_policy.limiting_reset_ts
_parse_reset_ts = poll_policy.parse_reset_ts


def _credits_confirmed_out(
    value: dict | str | None, *, allow_unlimited: bool = False
) -> bool:
    """A reading shows extra usage off or at its monthly limit. An unreadable
    one (an expired token, a failed fetch) shows nothing either way."""
    return isinstance(value, dict) and not _spend_has_room(
        value, allow_unlimited=allow_unlimited
    )


def _spend_has_room(
    value: dict | str | None, *, allow_unlimited: bool = False
) -> bool:
    """Extra usage is on and its monthly limit is not reached.

    Uncapped (``unlimited``) spend has no ceiling to bound paid overage, so it
    only counts as room when the user explicitly opts in.
    """
    spend = value.get("spend") if isinstance(value, dict) else None
    if not isinstance(spend, dict):
        return False
    if spend.get("limit_reached") is True:
        return False
    if spend.get("unlimited") is True:
        return allow_unlimited
    pct = spend.get("pct")
    return not isinstance(pct, bool) and isinstance(pct, (int, float)) and pct < 100


def _seven_day_reset_ts(usage: dict | str | None, now: float) -> float | None:
    """Epoch of an account's 7-day (weekly) window reset, or None if unknown
    or already past.

    The consume-first strategy ranks by this — the weekly window is the
    perishable quota (the 5-hour one recycles too fast to be worth planning
    around). A stale snapshot can carry a ``resets_at`` that has since
    elapsed; treated as a real instant it would sort the *just-rolled-over*
    account (the least perishable quota of all) as "soonest", so past ==
    unknown. Plain ``ts <= now``: RESET_SLACK_S is poll-scheduling lag
    tolerance, not ranking input — padding here would turn a genuinely
    imminent reset into a false reset-unknown hold.
    """
    if isinstance(usage, dict):
        window = usage.get("seven_day")
        if isinstance(window, dict):
            ts = _parse_reset_ts(window.get("resets_at"))
            if ts is not None and ts > now:
                return ts
    return None


def _reset_hour(ts: float) -> int:
    """Clock hour of a reset, the unit consume-first compares resets in.

    Resets a few minutes apart are a tie, broken by headroom: moving from 10%
    to 95% to gain four minutes wastes nothing worth saving. Borrowed from
    magpie's "smart" routing.
    """
    return int(ts // 3600)


def _binding_recovery_ts(
    usage: dict | str | None,
    models: Sequence[str],
    now: float,
    account_windows: Sequence[str] = ("5h", "7d"),
    gates: GateThresholds | None = None,
) -> float:
    """When this account's *binding* window comes back, as a sort key.

    The binding window is the one holding the account back — the highest
    utilization among the windows that gate it (the same set
    ``account_headroom`` measures, so ranking and headroom can never disagree
    about which window matters). Its reset is the moment the account becomes
    useful again.

    Not the weekly window: with every account in the 90s the thing that
    decides where to go is which 5-hour window rolls over first, and that is
    routinely minutes away while the weekly one is days away.

    Returns ``inf`` when unknown or already past, so such accounts sort last
    rather than masquerading as "back immediately" — a stale ``resets_at``
    would otherwise rank a snapshot nobody has refreshed above a measured,
    genuinely imminent one.
    """
    # Pick the BINDING window first, then ask for its reset. Filtering on the
    # reset before the max lets a lower window win whenever the binding one's
    # reset is unknown or past — measured: 7d at 95% with no resets_at and 5h
    # at 40% resetting in an hour returned "back in an hour", which is the
    # opposite of what binds. An account whose binding window has no usable
    # reset is one we cannot schedule around, and inf sorts it last.
    window = _binding_window(usage, models, account_windows, gates)
    if window is None:
        return float("inf")
    ts = _parse_reset_ts(window[2])
    return ts if ts is not None and ts > now else float("inf")


def _binding_window(
    usage: dict | str | None,
    models: Sequence[str],
    account_windows: Sequence[str] = ("5h", "7d"),
    gates: GateThresholds | None = None,
) -> tuple[str, float, str | None] | None:
    """The ``(label, pct, resets_at)`` window holding this account back, or
    None when no gating window is readable.

    Shared by ``_binding_recovery_ts`` and ``_binding_is_weekly`` so the
    reset the ranking sorts on and the window kind it reasons about are
    always the same window.
    """
    windows = list(oauth.relevant_windows(usage, models, account_windows))
    if not windows:
        return None
    # Per-gate thresholds: the window holding the account back is the one
    # closest to (or furthest past) its own wall, not the raw highest pct.
    # With no overrides every gate shares one threshold, so that window is
    # still the max-pct one and this branch is the historical selector.
    if gates is not None and gates.overrides:
        return min(
            windows,
            key=lambda w: (gates.for_label(w[0]) - w[1], -w[1]),
        )
    return max(windows, key=lambda w: w[1])


def _binding_is_weekly(
    usage: dict | str | None,
    models: Sequence[str],
    account_windows: Sequence[str] = ("5h", "7d"),
    gates: GateThresholds | None = None,
) -> bool:
    """Whether the window holding this account back is a weekly one: the
    account-wide 7-day window or a per-model weekly window. Not the rolling
    5-hour window, and not a refused-probe ``rejected`` window."""
    window = _binding_window(usage, models, account_windows, gates)
    return window is not None and window[0] not in (
        oauth.FIVE_HOUR_LABEL,
        oauth.REJECTED_LABEL,
    )


def _every_account_above_threshold(
    candidates: Sequence[str],
    headroom: dict[str, float | None],
    active_headroom: float | None,
    threshold: float,
) -> bool:
    """Whether the active account AND every measured candidate are at or over
    the threshold — the state where "land somewhere healthy" has no answer.

    Requires the active account's own headroom to be known: without it we do
    not know we are in this state, and guessing here would relax the landing
    rule on an ordinary tick. An unmeasured candidate does not block the
    verdict (it may be healthy, but it cannot be *chosen* either — the caller
    skips ``None`` headroom) as long as at least one candidate was measured.
    """
    if active_headroom is None or (100.0 - active_headroom) < threshold:
        return False
    measured = [headroom.get(n) for n in candidates if headroom.get(n) is not None]
    if not measured:
        return False
    return all((100.0 - h) >= threshold for h in measured)


def _waste_claimed(book: dict, key: str, reset: float) -> bool:
    """True when ``key`` was already warned for this reset.

    ``resets_at`` drifts by about a second between polls, so a stored reset
    within an hour counts as the same one.
    """
    prev = book.get(key)
    return (
        isinstance(prev, (int, float))
        and not isinstance(prev, bool)
        and abs(prev - reset) < 3600
    )


def _ref(number: str, email: str) -> dict:
    return {"number": int(number), "email": email}


def _candidate_readings(numbers: list[str], headroom: dict[str, float | None]) -> list[str]:
    """``"#2 88%"`` per candidate, or ``"#2 usage-unknown"``."""
    return [
        f"#{n} {100.0 - headroom[n]:.10g}%" if headroom.get(n) is not None else f"#{n} usage-unknown"
        for n in numbers
    ]


def _headroom_by_account(
    usage: dict[str, dict | str | None],
    models: tuple[str, ...],
    account_windows: tuple[str, ...] = ("5h", "7d"),
) -> dict[str, float | None]:
    """Per-account headroom derived from decision values."""
    return {
        num: oauth.account_headroom(
            value if isinstance(value, dict) else None, models, account_windows
        )
        for num, value in usage.items()
    }


def _active_reading_blind(entry: UsageEntry | None, now: float) -> bool:
    """Whether a 429 is keeping the ACTIVE account's usage from being read.

    True while the account's usage refresh is being refused with a 429 and
    the reading it left behind is older than ``STALE_OK_S``, or there is
    none.

    The store keeps such a reading decision-trusted until its window resets,
    because usage only rises within a window: the reading is a lower bound.
    A lower bound can show that an account has reached its line. It cannot
    show that the account is still below it, and the active account is the
    one being spent while its refresh is refused (a frozen 70% under a 90
    line while the account stood at 96%).

    So the engine reads the stored value in one direction only. At or over a
    line it acts on it like any other reading. Below every line, or with the
    store's trust gone (the window reset during the backoff), the tick counts
    toward ``unhealthy_ticks`` and the engine then leaves under the
    ``active-stale`` trigger: after the cooldown, and only for an account
    ``_rank_verified_landings`` accepts. With no such account it stays, since
    an account it cannot measure is no better a place to be.

    One 429 starts the count. A ``Retry-After: 3600`` is honored as a
    75-minute backoff (``usage_store._failure_backoff_s``), so waiting for a
    second refusal would wait that long.

    A reading another machine hands over (``ccswap import-usage``) is being
    refreshed there, so it is not blind. A failure other than a 429 keeps the
    store's own trust rules and, once those lapse, the failover.
    """
    return (
        entry is not None
        and entry.sentinel is None
        and entry.last_error == "http-429"
        and (entry.age_s is None or entry.age_s > STALE_OK_S)
        and not entry.held(now)
    )


def _reading_verified(entry: UsageEntry | None, now: float) -> bool:
    """Whether an account's stored reading is a current measurement: taken
    within the serve TTL, with no failed refresh since. ``fresh`` alone reads
    the time of the last success, which a later 429 does not move."""
    return (
        entry is not None
        and entry.sentinel is None
        and entry.consecutive_failures == 0
        and entry.fresh(now)
    )


_ENGINE_LABELS = {"claude": "Claude", "codex": "Codex", "agy": "Antigravity"}
# How long a restarted engine waits for the one it replaces to finish a tick.
ENGINE_RESTART_WAIT_S = 120.0


def _parked_exhausted(
    entry: UsageEntry | None,
    value: dict | str | None,
    models: Sequence[str],
    windows: Sequence[str],
    now: float,
) -> bool:
    """Whether a spent account is parked on its exhausted-cadence plan. Until
    its reset it cannot be a target, so a read that ignores plans (escalation,
    the ``active-stale`` landing) would only spend its request budget. A wider
    plan (a recent 429) is kept past the reset too. A plan due within
    ``RESET_SLACK_S`` counts as due, so that the ten-minute wake of a spent
    fleet reads a plan that jitter put just after it."""
    usage = value if isinstance(value, dict) else None
    headroom = oauth.account_headroom(usage, models, windows)
    reset_ts = _limiting_reset_ts(usage, models, windows)
    return (
        entry is not None
        and entry.next_poll_at is not None
        and now + poll_policy.RESET_SLACK_S < entry.next_poll_at
        and (entry.poll_interval_s or 0.0) >= poll_policy.EXHAUSTED_INTERVAL_S
        and headroom is not None
        and headroom <= 0
        and (
            reset_ts is None
            or now < reset_ts
            or entry.poll_interval_s > poll_policy.EXHAUSTED_INTERVAL_S
        )
    )


def engine_holder(root: Path, provider: str) -> int | None:
    """The process that last took ``provider``'s engine lock. The file outlives
    the engine, so this alone does not mean one is running."""
    try:
        return int((root / f".autoswitch-{provider}.pid").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def hold_engine_lock(root: Path, provider: str, dry_run: bool) -> FileLock | None:
    """The one-live-engine-per-provider lock, held for a ``run_loop``.

    The menu bar, the dashboard's Auto screen and ``ccswap auto`` can each
    host an engine; two live ones on a provider switch over each other. A
    dry run never switches, so it neither takes nor waits for the lock.
    Raises :class:`LockError` naming the holder's process when it is taken.
    """
    if dry_run:
        return None
    lock = FileLock(root / f".autoswitch-{provider}.lock")
    owner = root / f".autoswitch-{provider}.pid"
    if not lock.acquire(timeout=0):
        holder = engine_holder(root, provider)
        # This process holding it means a restart: the engine it just stopped
        # releases the lock once its current tick returns.
        if holder != os.getpid() or not lock.acquire(timeout=ENGINE_RESTART_WAIT_S):
            raise LockError(
                f"Another {_ENGINE_LABELS.get(provider, provider)} auto-switch is "
                f"already running{f' (process {holder})' if holder else ''}. "
                "Stop it before starting this one."
            )
    try:
        owner.write_text(str(os.getpid()), encoding="utf-8")
    except OSError:
        pass  # only names the holder in the refusal
    return lock


class _EngineStopped(Exception):
    """``stop()`` landed during a tick, which gives up at its next step.

    ``stop()`` only asks: the tick runs on, and the caller may have started the
    next engine already. An exception, so that a stop is never taken for a
    usage read that answered nothing and counted as unhealthy."""


def _stopped_event() -> NoSwitchEvent:
    return NoSwitchEvent(
        reason="engine-stopped",
        detail="this check was stopped before it finished",
    )


def _deliver(engine, event: AutoSwitchEvent) -> None:
    """Hand ``event`` to the engine's consumer, whose errors end no tick.

    A broken pipe means the consumer is gone. It is recorded rather than
    raised: ``--once`` must keep its 0/1/2/3 exit codes, and only ``run_loop``
    reads the flag. The wake ends the sleep this emit was made in.
    """
    try:
        engine.on_event(event)
    except Exception as exc:
        if isinstance(exc, BrokenPipeError):
            engine._consumer_gone = True
            engine._wake.set()
        _logger.warning("auto-switch event consumer raised: %s", exc)


class AutoSwitchEngine:
    """Threshold-policy auto-switcher over a :class:`ClaudeAccountSwitcher`.

    ``on_event`` receives every :class:`AutoSwitchEvent`. An ``Exception`` it
    raises is logged and dropped, so a broken frontend cannot fail a tick, and
    a ``BrokenPipeError`` also ends ``run_loop``. ``clock`` is wall time
    (persisted cooldown timestamps must survive processes).
    """

    def __init__(
        self,
        switcher: ClaudeAccountSwitcher,
        settings: AutoSwitchSettings,
        on_event: Callable[[AutoSwitchEvent], None],
        *,
        dry_run: bool = False,
        state_path: Path | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.switcher = switcher
        self.settings = settings
        # Model(s) whose per-model weekly limit also binds the switch decision
        # (empty = account-wide 5h/7d only). ``settings.model`` is a comma-
        # separated list ("Fable", "Opus,Sonnet", "all"); names in
        # ``settings.model_thresholds`` are gates too, even without ``model``.
        # Parsed once here and passed everywhere usage windows are read —
        # decisions, cadence, and reset scheduling must all see the same axes.
        self._models = effective_model_names(settings)
        # Which of the 5h/7d account-wide windows bind the decision
        # (``settings.windows``: "both" default, "5h", or "7d") — same
        # once-parsed-everywhere treatment as ``self._models`` above.
        self._windows = parse_window_selection(settings.windows)
        # Snapshotted at the start of each tick so a mid-tick apply_threshold
        # cannot split one decision across two thresholds. Poll planning uses
        # the live settings instead (see ``_pin_poll_inputs``).
        self._decision_gates = gate_thresholds(settings)
        self._decision_caps = settings.weekly_caps
        # Poll plans written by the collector must key on the same threshold/
        # models/windows the engine decides with (CLI overrides included), not
        # on whatever the settings file happens to say.
        self._pin_poll_inputs()
        self.on_event = on_event
        self.dry_run = dry_run
        self._notifier = EventNotifier.for_engine(switcher.backup_dir, "claude", dry_run)
        self.state_path = state_path or (switcher.backup_dir / STATE_FILENAME)
        self.clock = clock
        self._warmup = None
        # Resets already warned about this run; covers dry-run, which never
        # writes the state file.
        self._waste_seen: dict[str, float] = {}
        self._stop = threading.Event()
        # Cuts the current inter-tick sleep short (a session threshold change
        # from the TUI should show a fresh decision now, not next interval).
        self._wake = threading.Event()
        self._unhealthy_ticks = 0
        self._health_account: str | None = None
        self._unknown_departure: str | None = self._read_state().get("unknownDeparture")
        # Slot -> (access token, when) of an identity lookup not yet settled.
        self._unanswered: dict[str, tuple[str, float]] = {}
        # Fingerprint of the login the last freshen judged, for the record of
        # a refusal.
        self._refused_fp: str | None = None
        self._home_block_status: str | None = None
        self._slot_warned: set[str] = set()
        # Both set per tick: a known-reset sleep target, and whether a BLOCKED
        # outcome is static enough (truly exhausted / no candidates) to wait
        # longer than the normal interval.
        self._sleep_until_ts: float | None = None
        self._blocked_wait_long = False
        # Idle-hold: when the active token expired while Claude Code owns it
        # (and is therefore idle), crawl instead of counting unhealthy ticks.
        # ``_idle_hold_since`` survives across ticks (elapsed-time cap);
        # ``_idle_hold_slow`` is per-tick like ``_blocked_wait_long``.
        self._idle_hold_since: float | None = None
        self._idle_hold_slow = False
        # Set once the network cause of an expired active token is logged;
        # cleared when the outage ends so the next one is logged again.
        self._network_outage_logged = False
        # Refresh-ahead: per slot, the earliest clock() at which to read the
        # active credential again and whether that is the window opening
        # (worth waking for); plus this tick's wake time for the active slot.
        self._ahead_next_at: dict[str, tuple[float, bool]] = {}
        self._ahead_wake_at: float | None = None
        # One-shot typo guard for ``autoswitch.model``: resolved (and possibly
        # warned) on the first tick where every relevant account has readable
        # usage — adaptive polling legitimately leaves gaps before that.
        self._model_check_done = not self._models

    # -- state file ---------------------------------------------------------

    def _state_lock(self) -> FileLock:
        return FileLock(self.state_path.parent / ".autoswitch_state.lock")

    def _read_state(self) -> dict:
        return read_json_dict(self.state_path)

    def _mutate_state(self, mutator: Callable[[dict], None]) -> dict:
        """Read-modify-write the state file under its lock; returns new state.

        The lock prevents two concurrent engines (loop + cron ``--once``) from
        overwriting each other's quarantine/cooldown updates. Never called
        while any other lock is held.
        """
        with self._state_lock():
            state = self._read_state()
            state["schemaVersion"] = STATE_SCHEMA_VERSION
            mutator(state)
            atomic_write_json(self.state_path, state)
            return state

    # -- quarantine -----------------------------------------------------------

    def _quarantine(
        self, number: str, email: str, reason: str, fingerprint: str | None = None
    ) -> None:
        fingerprint = fingerprint or _refresh_fingerprint(
            self.switcher.read_account_credentials(number, email)
        )

        def add(state: dict) -> None:
            state.setdefault("quarantine", {})[number] = {
                "email": email,
                "reason": reason,
                "at": get_timestamp(),
                "refreshTokenFingerprint": fingerprint,
            }

        self._mutate_state(add)
        self._emit(QuarantineEvent(number=number, email=email, reason=reason))

    def _release_recovered_quarantines(self, state: dict) -> dict:
        """Drop quarantine entries whose credential was replaced since.

        A changed refresh-token fingerprint (or a removed/re-added slot) means
        the user re-logged in and re-captured the account — the dead lineage
        is gone, so it re-enters rotation. An identity conflict needs more:
        that login works, so a renewal changes the fingerprint too, and the
        slot comes back only with a login of its own account.
        """
        quarantine = state.get("quarantine")
        if not isinstance(quarantine, dict) or not quarantine:
            return state
        to_release: list[tuple[str, dict, str, str]] = []
        refused: list[tuple[str, dict, str]] = []
        for number, entry in quarantine.items():
            email_now = self.switcher.account_email(number)
            if not email_now or email_now != entry.get("email"):
                to_release.append(
                    (number, entry, entry.get("email", ""), "account-replaced")
                )
                continue
            # A failed read gives "", which is not a new login: judge nothing
            # from it.
            creds, unreadable = self.switcher._read_account_credentials_ex(
                number, email_now
            )
            if unreadable:
                continue
            fingerprint = _refresh_fingerprint(creds)
            if fingerprint == entry.get("refreshTokenFingerprint"):
                continue
            if entry.get("reason") == "identity-conflict":
                self._check_stop()
                try:
                    own = self._holds_own_login(number, creds)
                except Exception as e:  # the uuid backfill locks and writes
                    _logger.debug("identity check of account %s: %r", number, e)
                    continue
                if own is False:
                    refused.append((number, entry, fingerprint))
                if not own:
                    continue
            to_release.append((number, entry, email_now, "credentials-replaced"))
        if not to_release and not refused:
            return state

        released: list[tuple[str, str, str]] = []

        def settle(s: dict) -> None:
            q = s.get("quarantine")
            if isinstance(q, dict):
                # Only an entry still the one judged: judging can make a request.
                for number, entry, email, reason in to_release:
                    if q.get(number) == entry:
                        del q[number]
                        released.append((number, email, reason))
                for number, entry, fingerprint in refused:
                    if q.get(number) == entry:
                        q[number] = {
                            **entry, "refreshTokenFingerprint": fingerprint,
                        }

        state = self._mutate_state(settle)
        for number, email, reason in released:
            self._emit(UnquarantineEvent(number=number, email=email, reason=reason))
        return state

    def _holds_own_login(self, number: str, creds: str) -> bool | None:
        """Whether the login in a slot set aside for an identity conflict is
        the slot's own account. ``False``: the profile endpoint says it is not.
        ``None``: not shown, judged again at a later tick.
        """
        if not creds:
            return None  # no login stored
        data = oauth.extract_oauth_data(creds)
        if data is None:
            # An API-key slot holds a bare key. Anything else is not a login.
            return self.switcher.account_kind_for(number) == "api_key" or None
        if not data.get("refreshToken"):
            # A person stored it: no renewal makes one. Both empty is no login.
            return True if data.get("accessToken") else None
        ids = oauth.login_account_ids(creds)
        if ids:
            account, org = ids
            # One account has one uuid in every organisation, so ids naming
            # none do not settle a slot that records one.
            slot_org = self.switcher.account_identity(number)["organizationUuid"]
            if org or not slot_org:
                verdict = self.switcher._resolved_matches_slot_identity(number, {
                    "uuid": account, "email": None,
                    "organizationUuid": org or None,
                })
                if verdict is not None:
                    return verdict or None  # judging ids again is free
        token = data.get("accessToken")
        if not token or oauth.is_oauth_token_expired(data.get("expiresAt")):
            return None
        asked, at = self._unanswered.get(number, (None, 0.0))
        if token == asked and 0 <= self.clock() - at < PROFILE_RETRY_S:
            return None
        # Forgotten only once the answer settles it: no answer, a partial one
        # and a failed uuid record all wait.
        self._unanswered[number] = (token, self.clock())
        profile = oauth.fetch_oauth_profile(token)
        if profile is None:
            return None
        verdict = self.switcher._resolved_matches_slot_identity(number, profile)
        if verdict is not None:
            del self._unanswered[number]
        return verdict

    # -- freshening -----------------------------------------------------------

    def _refresh_ahead(self, number: str, email: str) -> str:
        """Refresh the active Claude login ``refreshAheadMinutes`` before it
        expires, so one long-lived process rotates it instead of every
        Claude Code session racing in its own 5-minute buffer (upstream
        claude-swap#510). Each running session takes one 401 on the old
        access token and adopts the new one from the store without a POST.

        At most one attempt per slot per lead time, whatever the outcome: a
        POST that timed out may already have rotated the grant, and sending
        the old refresh token again could revoke the lineage. Anything that
        isn't refreshed here falls back to today's expiry path. Returns a
        status string and never changes the tick outcome.
        """
        self._ahead_wake_at = None
        minutes = self.settings.refresh_ahead_minutes
        if not minutes or self.dry_run:
            return "off"
        now = self.clock()
        next_at, wake = self._ahead_next_at.get(number, (0.0, False))
        if now < next_at:
            self._ahead_wake_at = next_at if wake else None
            return "waiting"
        lead_s = minutes * 60
        try:
            if self.switcher.account_kind_for(number) == "api_key":
                return "api-key"
            if not self.switcher.session_profile_quiescent_for(number, email):
                # One lineage in two config dirs, or a record we can't read; leave it.
                return "live-session"
            status, expires_at = self.switcher.refresh_active_ahead(
                number, email, int(lead_s * 1000)
            )
        except Exception:
            _logger.warning(
                "Refresh-ahead for account %s failed unexpectedly.", number,
                exc_info=True,
            )
            status, expires_at = "error", None
        if status == "not-due":
            # No keychain read until the token enters the window.
            self._ahead_wake_at = expires_at / 1000 - lead_s
            self._ahead_next_at[number] = (self._ahead_wake_at, True)
        elif status in ("no-oauth", "in-buffer"):
            # Nothing to do until Claude Code or a re-login replaces it; look
            # again in five minutes rather than read the keychain every tick.
            self._ahead_next_at[number] = (now + 300.0, False)
        elif status in ("busy", "live-write-failed"):
            # No POST behind a busy lock; an unwritten successor retries as a
            # no-POST restore. Neither should wait out the lead time.
            # ("unpersisted" has nothing to restore and falls through.)
            self._ahead_wake_at = now + (60.0 if status == "busy" else 30.0)
            self._ahead_next_at[number] = (self._ahead_wake_at, True)
            log = _logger.info if status == "busy" else _logger.warning
            log("Refresh-ahead for account %s: %s.", number, status)
        else:
            self._ahead_next_at[number] = (now + lead_s, False)
            log = (
                _logger.info if status in ("refreshed", "deferred")
                else _logger.warning
            )
            log("Refresh-ahead for account %s: %s.", number, status)
        return status

    def _session_blocks_switch(self, number: str, email: str) -> str | None:
        """``"live-session"`` when the account has a live `ccswap run` session,
        ``"unreadable-session"`` when a session record could not be read, else
        None.

        A live session owns this account's token in its own profile, so making
        it the default login too would put one rotating refresh token in two
        config dirs with nobody reading the warning, and the session is already
        using its quota. An unreadable record is not evidence that nothing is
        live. Manual switch_to warns and proceeds; auto skips.
        """
        if self.switcher.live_session_pids_for(number, email):
            return "live-session"
        session_dir = self.switcher._session_dir(number, email)
        warned = f"sessions:{session_dir}"
        if self.switcher.session_profile_quiescent_for(number, email):
            self._slot_warned.discard(warned)
            return None
        if warned not in self._slot_warned:
            # Only this line names the folder. The record is Claude Code's,
            # so ccswap does not delete it.
            self._slot_warned.add(warned)
            _logger.warning(
                "Account-%s (%s): a session record in %s could not be read, so "
                "whether a Claude instance is live cannot be determined; "
                "auto-switch passes over the account until the record can be "
                "read or is removed",
                number, email, session_dir / "sessions",
            )
        return "unreadable-session"

    def _freshen_target(self, number: str, email: str) -> str:
        """Ensure a candidate's stored token outlives Claude Code's 5-min
        refresh buffer before it gets activated.

        Returns ``"ok"``, ``"invalid_grant"`` (dead lineage — quarantine),
        ``"identity-conflict"`` (alive but authenticates as a different
        account — quarantine, do not activate), ``"transient"`` (network
        trouble — try again next tick), ``"skip-live-session"``,
        ``"skip-unreadable-session"`` or ``"skip-live-login"`` (the live
        login already holds this slot's grant). Only ever touches the slot's *backup* store; the active
        credential belongs to Claude Code.
        """
        self._refused_fp = None
        if self.switcher.account_kind_for(number) == "api_key":
            return "ok"  # API keys don't expire/refresh
        # Before the refresh below: a live session may already have rotated
        # past the stored grant that a freshen would consume.
        if blocked := self._session_blocks_switch(number, email):
            return f"skip-{blocked}"
        creds = self.switcher.read_account_credentials(number, email)
        if not creds:
            return "transient"
        data = oauth.extract_oauth_data(creds)
        if not data:
            self._refused_fp = _refresh_fingerprint(creds)
            return "invalid_grant"
        expires_at = data.get("expiresAt")
        now_ms = self.clock() * 1000
        near_expiry = (
            isinstance(expires_at, (int, float))
            and now_ms + FRESHEN_BUFFER_MS >= expires_at
        )
        if not near_expiry:
            return "ok"
        # The consume gate serializes every backup-rt POST (the recovery
        # branch in `_fetch_active_usage` is a second call site, under the
        # same per-slot consume lock):
        # it re-reads under the slot lock (our snapshot may be superseded),
        # consults the session profile for a newer generation, and persists
        # via fingerprint CAS — so a freshen racing the collector (or a
        # sibling surface) can no longer double-consume one grant.
        outcome = self.switcher.consume_backup_grant(number, email, creds)
        # Noted now, as the slot may be unreadable when a refusal is recorded:
        # the login the gate returned, or without one the login it POSTed.
        self._refused_fp = (
            _refresh_fingerprint(outcome.credentials or "") or outcome.consumed_fp
        )
        if outcome.error is None and outcome.credentials:
            # The gate already persisted the successor (or adopted a racing
            # writer's newer lineage) under its own lock.
            if self._note_token_identity(number, outcome.token_account):
                # The slot's stored credential authenticates as a *different*
                # account — activating it would put the user on the wrong
                # account with every gauge reading normal. Not a viable
                # target; the caller quarantines it (released automatically
                # once the slot holds its own account's login again).
                return "identity-conflict"
            return "ok"
        if outcome.error in ("invalid_grant", "no_refresh_token"):
            return "invalid_grant"
        if outcome.error == "live-login":
            # The live login already holds this slot's grant, so the gate
            # left it to Claude Code. Not network trouble and not a dead
            # token: pass over the candidate for this tick.
            return "skip-live-login"
        if outcome.error in _SYSTEMIC_STATUSES:
            # Deterministic conditions, not network trouble: every candidate
            # refuses identically and keeps refusing until something outside
            # this process changes — the shell for store-unmirrored (an
            # inherited CLAUDE_SECURESTORAGE_CONFIG_DIR), our OAuth client
            # registration for invalid_client. Reported distinctly so the tick
            # error names the real cause instead of "(network?)", which would
            # send the user to check a connection that is fine.
            return outcome.error
        return "transient"

    def _note_token_identity(
        self, number: str, token_account: dict | None
    ) -> bool:
        """Use the token endpoint's free identity to verify/backfill a slot.

        The refresh grant just ran against the slot's own stored credential,
        so ``token_account`` (when the server includes it) names who that
        credential really is. Returns True on a *conflict*: the credential
        authenticates under a different organization than the slot records
        (org compared first, whenever both sides record one), or as a
        different account uuid. An empty slot uuid (blank-uuid records from
        older versions, add-token placeholders) is backfilled — but only
        when no org conflict exists: a wrong-org credential is evidence the
        slot holds the wrong account, and backfilling *its* uuid would
        poison the slot's identity record (backfill never rewrites a
        non-empty uuid, so that corruption would be sticky).

        ``_parse_token_account`` already enforces a strict boundary, but this
        identity is opportunistic — re-check types here so malformed data can
        never break the freshen that carried it (the successor credential is
        already persisted by the time this runs).
        """
        if not isinstance(token_account, dict):
            return False
        ta_uuid = token_account.get("uuid")
        if not isinstance(ta_uuid, str) or not ta_uuid.strip():
            return False
        ta_uuid = ta_uuid.strip()
        slot_identity = self.switcher.account_identity(number)
        ta_org = token_account.get("organizationUuid")
        slot_org = slot_identity.get("organizationUuid") or ""
        if isinstance(ta_org, str) and ta_org and slot_org and ta_org != slot_org:
            return True
        if not slot_identity.get("uuid"):
            try:
                self.switcher.backfill_account_uuid(number, ta_uuid)
            except Exception as e:  # never let bookkeeping break a freshen
                _logger.debug("uuid backfill failed for account %s: %r", number, e)
            return False
        return slot_identity["uuid"] != ta_uuid

    # -- tick -----------------------------------------------------------------

    def _check_stop(self) -> None:
        if self._stop.is_set():
            raise _EngineStopped()

    def tick(self) -> TickOutcome:
        """Evaluate once: poll usage, maybe switch. Never raises."""
        try:
            outcome = self._tick_inner()
            self._persist_health_counters(self._health_account)
            if self.settings.warmup_five_hour and not self._stop.is_set():
                from ccswap.warmup import WarmupEngine

                if self._warmup is None:
                    self._warmup = WarmupEngine(
                        self.switcher, self.clock,
                        lambda message: self._emit(WarmupEvent(message=message)),
                        lambda: self.settings.warmup_five_hour and not self._stop.is_set(),
                    )
                try:
                    self._warmup.tick(dry_run=self.dry_run)
                except Exception:
                    self._emit(WarmupEvent(message="Warmup unavailable; switching continues"))
            return outcome
        except _EngineStopped:
            self._emit(_stopped_event())
            return TickOutcome.NO_ACTION
        except ClaudeSwitchError as e:
            self._emit(ErrorEvent(message=str(e), transient=True))
            return TickOutcome.ERROR
        except Exception as e:  # pragma: no cover - safety net
            self._emit(
                ErrorEvent(message=f"{type(e).__name__}: {e}", transient=True)
            )
            return TickOutcome.ERROR

    @staticmethod
    def _parse_spend_baseline(raw: object) -> tuple[float, float | None] | None:
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw) and raw >= 0:
            return float(raw), None
        if isinstance(raw, dict):
            used = raw.get("used")
            if isinstance(used, (int, float)) and not isinstance(used, bool) and math.isfinite(used) and used >= 0:
                fetched = raw.get("fetchedAt")
                fetched_f = (
                    float(fetched)
                    if isinstance(fetched, (int, float)) and not isinstance(fetched, bool) and math.isfinite(fetched)
                    else None
                )
                return float(used), fetched_f
        return None

    def _check_spend_alerts(
        self,
        usage: dict,
        entries: Mapping[str, UsageEntry] | None = None,
        state: dict | None = None,
    ) -> None:
        """Emit ``spend-active`` when extra usage starts (0 -> >0) and
        ``spend-increase`` whenever an account's spend rises by at least
        ``notify.spendStepUsd``.

        Baselines persist in ``autoswitch_state.json`` under the state lock so
        ``auto --once`` can fire alerts across invocations and two concurrent
        engines (menu bar + daemon) never both emit the same alert.
        """
        try:
            from ccswap.settings import load_notify_settings

            step = load_notify_settings(self.switcher.backup_dir).spend_step_usd
            accounts = (self.switcher._get_sequence_data() or {}).get("accounts", {})
            observations: list[tuple[str, float, float | None, dict, float | None, str, bool]] = []
            for num, value in usage.items():
                if not isinstance(value, dict):
                    continue
                spend = value.get("spend")
                if not isinstance(spend, dict):
                    continue
                used = spend.get("used")
                if (
                    isinstance(used, bool)
                    or not isinstance(used, (int, float))
                    or not math.isfinite(used)
                    or used < 0
                ):
                    continue
                used_f = float(used)
                entry = entries.get(num) if entries is not None else None
                fetched = getattr(entry, "fetched_at", None)
                fetched_f = (
                    float(fetched)
                    if isinstance(fetched, (int, float)) and not isinstance(fetched, bool) and math.isfinite(fetched)
                    else None
                )
                acct_meta = accounts.get(num) or {}
                email = acct_meta.get("email") or self.switcher.account_email(num) or ""
                org = acct_meta.get("organizationUuid") or ""
                key = f"{email.lower()}:{org}" if email else str(num)
                ref = {"number": num, "email": email}
                limit = spend.get("limit")
                currency = str(spend.get("currency") or "USD")
                unlimited = bool(spend.get("unlimited") or limit is None)
                observations.append((key, used_f, fetched_f, ref, limit, currency, unlimited))
            if not observations:
                return

            def apply(book: dict) -> tuple[list[SpendAlertEvent], bool]:
                events: list[SpendAlertEvent] = []
                dirty = False
                for key, used_f, fetched_f, ref, limit, currency, unlimited in observations:
                    record = {"used": used_f}
                    if fetched_f is not None:
                        record["fetchedAt"] = fetched_f
                    prev_entry = self._parse_spend_baseline(book.get(key))
                    if prev_entry is None:
                        book[key] = record
                        dirty = True
                        continue
                    prev, prev_fetched = prev_entry
                    # Another engine's older cached reading must never move the
                    # baseline: rewinding it duplicates an alert, and comparing a
                    # pre-reset reading to a post-reset baseline fakes one.
                    if fetched_f is not None and prev_fetched is not None and fetched_f < prev_fetched:
                        continue
                    if used_f < prev:
                        if fetched_f is not None and prev_fetched is not None and fetched_f == prev_fetched:
                            continue
                        # Billing cycle reset.
                        book[key] = record
                        dirty = True
                        continue
                    delta = used_f - prev
                    if delta <= 0:
                        continue
                    if prev == 0.0 and used_f > 0.0:
                        book[key] = record
                        dirty = True
                        events.append(
                            SpendActiveEvent(
                                account=ref,
                                used=used_f,
                                limit=limit,
                                currency=currency,
                                delta=delta,
                                unlimited=unlimited,
                            )
                        )
                    elif delta >= step:
                        book[key] = record
                        dirty = True
                        events.append(
                            SpendIncreaseEvent(
                                account=ref,
                                used=used_f,
                                limit=limit,
                                currency=currency,
                                delta=delta,
                                unlimited=unlimited,
                            )
                        )
                return events, dirty

            if self.dry_run:
                if not hasattr(self, "_spend_seen"):
                    saved = (state if state is not None else self._read_state()).get("spendBaseline")
                    self._spend_seen: dict = dict(saved) if isinstance(saved, dict) else {}
                claimed, _ = apply(self._spend_seen)
            else:
                saved = (state if state is not None else self._read_state()).get("spendBaseline")
                probe = dict(saved) if isinstance(saved, dict) else {}
                _, dirty = apply(probe)
                if not dirty:
                    return
                claimed = []

                def store(s: dict) -> None:
                    current_book = s.get("spendBaseline")
                    current_book = dict(current_book) if isinstance(current_book, dict) else {}
                    events, _ = apply(current_book)
                    claimed.extend(events)
                    s["spendBaseline"] = current_book

                self._mutate_state(store)

            for event in claimed:
                self._emit(event)
        except Exception:
            _logger.debug("spend alert check failed", exc_info=True)

    def _check_relogin_required(
        self, current: str | None, entries: Mapping[str, UsageEntry]
    ) -> None:
        """Emit ``relogin-required`` for each enabled OAuth account whose login is gone."""
        disabled = set(self.switcher.disabled_account_numbers())
        for num, entry in entries.items():
            if num in disabled or self.switcher.account_kind_for(num) == "api_key":
                continue
            sentinel = entry.sentinel
            if sentinel not in (USAGE_RELOGIN_REQUIRED, USAGE_NO_CREDENTIALS):
                continue
            email = self.switcher.account_email(num) or ""
            instruction = (
                "run '/login' in Claude Code, then 'ccswap add'"
                if num == current
                else f"run 'ccswap relogin {num}'"
            )
            self._emit(
                ReloginRequiredEvent(
                    account=_ref(num, email),
                    reason=sentinel,
                    instruction=instruction,
                )
            )

    def _check_waste(self, usage: dict) -> None:
        """Warn once per account per weekly reset when much of it is unused.

        Reads only the usage already polled this tick. The warned reset is
        kept in the state file so a restarted loop does not repeat it.
        """
        try:
            cfg = load_usage_settings(self.switcher.backup_dir)
            if not cfg.waste_warning:
                return
            now = self.clock()
            candidates: dict[str, tuple[float, WasteWarningEvent]] = {}
            accounts = (self.switcher._get_sequence_data() or {}).get("accounts", {})
            for num, value in usage.items():
                if not isinstance(value, dict):
                    continue
                window = value.get("seven_day")
                pct = window.get("pct") if isinstance(window, dict) else None
                reset = _seven_day_reset_ts(value, now)
                if (
                    isinstance(pct, bool)
                    or not isinstance(pct, (int, float))
                    or reset is None
                ):
                    continue
                hours_left = (reset - now) / 3600
                unused = 100.0 - pct
                if hours_left > cfg.waste_warning_hours or unused < cfg.waste_warning_pct:
                    continue
                email = self.switcher.account_email(num) or ""
                # Email plus org, not slot number, so renumbering does not
                # re-warn while sibling accounts sharing an email stay apart.
                org = accounts.get(str(num), {}).get("organizationUuid") or ""
                key = f"{email.lower()}:{org}" if email else str(num)
                if _waste_claimed(self._waste_seen, key, reset):
                    continue
                candidates[key] = (
                    reset,
                    WasteWarningEvent(
                        account=_ref(num, email),
                        hours_left=hours_left,
                        unused_pct=unused,
                    ),
                )
            if not candidates:
                return
            claimed: set[str] = set()

            def claim(book: dict) -> None:
                for key, (reset, _ev) in candidates.items():
                    if not _waste_claimed(book, key, reset):
                        book[key] = reset
                        claimed.add(key)

            if self.dry_run:
                claim(self._waste_seen)
            else:
                def store(state: dict) -> None:
                    saved = state.get("wasteWarned")
                    saved = saved if isinstance(saved, dict) else {}
                    claim(saved)
                    # Drop resets long past so the map does not grow forever.
                    state["wasteWarned"] = {
                        k: v for k, v in saved.items()
                        if isinstance(v, (int, float)) and v > now - 86400
                    }

                self._mutate_state(store)
                # Cache keys another engine or an earlier run claimed too, so
                # they do not cost a locked state rewrite every tick.
                for key, (reset, _ev) in candidates.items():
                    self._waste_seen[key] = reset
            # Only the engine that claimed a key notifies, so two engines
            # ticking together do not both warn.
            for key in claimed:
                self._emit(candidates[key][1])
        except Exception as e:  # a warning must never break a tick
            _logger.debug("waste warning check failed: %r", e)

    def _load_health_counters(self, state: dict, current: str) -> None:
        """Seed the unreadable-active counters from the state file.

        They are persisted so a fresh engine per tick (``auto --once``) keeps
        counting toward failover instead of restarting at zero. Counters left
        by another account, or by a tick longer ago than twice the idle-hold cap,
        are dropped. Until the managed active account changes the in-memory values
        are authoritative, so dry-run (which never persists) and long gaps
        between loop ticks keep their progress.
        """
        ticks = state.get("unhealthyTicks")
        since = state.get("idleHoldSince")
        at = state.get("healthTickAt")
        fresh = (
            state.get("healthAccount") == current
            and isinstance(at, (int, float))
            and not isinstance(at, bool)
            and 0 <= self.clock() - at <= 2 * IDLE_HOLD_MAX_S
        )
        self._unhealthy_ticks = (
            ticks
            if fresh
            and isinstance(ticks, int)
            and not isinstance(ticks, bool)
            and ticks > 0
            else 0
        )
        self._idle_hold_since = (
            float(since)
            if fresh
            and isinstance(since, (int, float))
            and not isinstance(since, bool)
            else None
        )

    def _persist_health_counters(self, current: str | None) -> None:
        if self.dry_run:
            return
        ticks, since = self._unhealthy_ticks, self._idle_hold_since
        departure = self._unknown_departure
        now = self.clock()

        def store(state: dict) -> None:
            if departure is not None:
                state["unknownDeparture"] = departure
            else:
                state.pop("unknownDeparture", None)
            if current is not None and (ticks or since is not None):
                state["unhealthyTicks"] = ticks
                state["idleHoldSince"] = since
                state["healthAccount"] = current
                state["healthTickAt"] = now
            else:
                for key in (
                    "unhealthyTicks", "idleHoldSince", "healthAccount",
                    "healthTickAt",
                ):
                    state.pop(key, None)

        stored = self._read_state()
        if (
            not (ticks or since is not None)
            and "healthAccount" not in stored
            and departure is None
            and "unknownDeparture" not in stored
        ):
            return
        self._mutate_state(store)

    def _tick_inner(self) -> TickOutcome:
        self._sleep_until_ts = None
        self._ahead_wake_at = None
        self._blocked_wait_long = False
        self._idle_hold_slow = False
        # Before anything below writes state or spends a refresh grant.
        self._check_stop()
        settings = self.settings
        # Frozen with `settings` above. apply_threshold()/apply_gates() may
        # replace self.settings mid-tick; this tick keeps deciding on the
        # snapshot. A gate added for a new model (Fable=40 with no
        # autoswitch.model) brings its window in here, never partway through.
        self._decision_gates = gate_thresholds(settings)
        self._decision_caps = settings.weekly_caps
        models = effective_model_names(settings)
        if models != self._models:
            self._models = models
            self._model_check_done = not models
        state = self._read_state()
        if not self.dry_run:
            # Dry-run must not write anything, so recovered quarantines are
            # only released (state mutation) on real ticks.
            state = self._release_recovered_quarantines(state)
        quarantined = set(
            state.get("quarantine", {})
            if isinstance(state.get("quarantine"), dict)
            else {}
        )

        current = self.switcher.current_account_number()
        if current != self._unknown_departure:
            self._unknown_departure = None
        # A tick with no managed active account keeps the current context;
        # a different account reseeds from the state file so its counts are
        # never inherited from the previous one.
        if current is not None and current != self._health_account:
            self._load_health_counters(state, current)
            self._health_account = current
        if current is None:
            self._emit(
                PollEvent(active=None, headroom={}, threshold=settings.threshold)
            )
            if self.switcher.has_live_login():
                # Live login exists but cswap doesn't manage it: never act —
                # a switch would overwrite it without a backup.
                self._emit(
                    NoSwitchEvent(
                        reason="unmanaged-active-account",
                        detail="run 'ccswap --add-account' to include it in rotation",
                    )
                )
            else:
                self._emit(
                    NoSwitchEvent(
                        reason="no-active-account",
                        detail="log in and run 'ccswap --add-account' first",
                    )
                )
            return TickOutcome.NO_ACTION

        current_email = self.switcher.account_email(current)
        active_ref = _ref(current, current_email) if current_email else {
            "number": int(current),
            "email": "",
        }

        if current not in quarantined:
            self._check_stop()
            self._refresh_ahead(current, current_email)
        entries, usage, headroom = self._collect_scheduled_usage(
            current, quarantined, threshold=settings.threshold
        )
        if current == self._unknown_departure:
            if usage.get(current) is None:
                self._unhealthy_ticks = 0
            self._unknown_departure = None
        policy = self._policy_headroom_map(usage, headroom)
        self._emit(
            PollEvent(
                active=active_ref,
                headroom=headroom,
                threshold=settings.threshold,
                fetch_errors={
                    num: entry.last_error
                    for num, entry in entries.items()
                    if usage.get(num) is None and entry.last_error
                },
                windows={
                    num: pcts
                    for num, value in usage.items()
                    if (pcts := _window_pcts(
                        value if isinstance(value, dict) else None,
                        self._models,
                        self._windows,
                    ))
                },
            )
        )

        self._check_waste(usage)
        self._check_spend_alerts(usage, entries=entries, state=state)
        self._check_relogin_required(current, entries)

        if not self._model_check_done:
            self._check_model_names(quarantined, usage)

        active_is_api_key = self.switcher.account_kind_for(current) == "api_key"
        if active_is_api_key and not settings.include_api_key_accounts:
            self._emit(
                NoSwitchEvent(
                    reason="active-api-key",
                    detail="API-key accounts have no quota to watch",
                )
            )
            return TickOutcome.NO_ACTION

        parked_on = state.get("creditFallbackParked")
        parked_switch = state.get("creditFallbackParkedSwitch")
        if parked_on is not None and (
            parked_on != current
            # Switched away and back by hand between ticks: the same slot, a newer switch.
            or parked_switch != self._last_switch_stamp()
            or self._clears_gates(usage.get(current), headroom.get(current), settings.threshold)
            or _credits_confirmed_out(
                usage.get(current),
                allow_unlimited=settings.credit_fallback_allow_unlimited,
            )
        ):
            # Left by hand, back under its gates on free quota, or out of
            # credits: the park is over, and a later credit top-up must not revive it.
            stale, parked_on = parked_on, None
            if not self.dry_run:
                def end_park(s: dict) -> None:
                    # Another engine (a cron --once) may have parked again since we read.
                    if (s.get("creditFallbackParked"), s.get("creditFallbackParkedSwitch")) != (
                        stale, parked_switch
                    ):
                        return
                    s.pop("creditFallbackParked")
                    s.pop("creditFallbackParkedSwitch", None)

                state = self._mutate_state(end_park)

        home_num = self._account_slot(settings.home_account, "autoswitch.homeAccount")
        if (
            home_num is not None and home_num != current and home_num not in quarantined
            # Returning home is a voluntary move; a standby home waits until no regular account has room.
            and home_num not in {num for num, _ in self.switcher.standby_accounts()}
        ):
            returned = self._try_return_home(
                home_num, current, settings, state, entries, usage, headroom, policy,
            )
            if returned is not None:
                return returned

        active_headroom = headroom.get(current)
        active_policy = policy.get(current)
        active_entry = entries.get(current)
        if self._decision_gates.overrides:
            at_line = (
                active_policy is not None
                and (100.0 - active_policy) >= settings.threshold
            )
        else:
            at_line = (
                active_headroom is not None
                and (100.0 - active_headroom) >= settings.threshold
            )
        if (
            not active_is_api_key
            and not at_line
            and _active_reading_blind(active_entry, self.clock())
        ):
            # A reading at or over its line never comes here: a crossing the
            # store still trusts is acted on below, at once.
            self._idle_hold_since = None
            self._unhealthy_ticks += 1
            if self._unhealthy_ticks < settings.unhealthy_ticks:
                self._emit(
                    NoSwitchEvent(
                        reason="active-usage-stale",
                        detail=(
                            f"{self._blind_detail(usage.get(current), active_headroom, active_entry)}; "
                            f"{self._unhealthy_ticks}/{settings.unhealthy_ticks} "
                            "before moving to an account with a recent reading"
                        ),
                    )
                )
                return TickOutcome.NO_ACTION
            trigger = "active-stale"
        elif active_is_api_key:
            # An active API key reads no quota by design (headroom None): a
            # resting state, not a failing poll. Counted as unhealthy it failed
            # over to a nearly spent subscription, then bounced back. Hold it
            # until a subscription is under its threshold(s), then leave as an
            # exhausted account would be left (at-limit ranking).
            self._unhealthy_ticks = 0
            self._idle_hold_since = None
            # Same test the engine applies to an active account, per candidate.
            overrides = bool(self._decision_gates.overrides)
            recovered = [
                num
                for num in self.switcher.switchable_account_numbers()
                if num != current
                and num not in quarantined
                and self.switcher.account_kind_for(num) != "api_key"
                and (policy if overrides else headroom).get(num) is not None
                and (100.0 - (policy if overrides else headroom)[num])
                < settings.threshold
            ]
            if not recovered:
                self._emit(
                    NoSwitchEvent(
                        reason="active-api-key",
                        detail=(
                            "holding the API key until a subscription account "
                            "is below the threshold"
                        ),
                    )
                )
                return TickOutcome.NO_ACTION
            active_headroom = 0.0
            trigger = "at-limit"
        elif active_headroom is not None:
            self._unhealthy_ticks = 0
            self._idle_hold_since = None
            self._network_outage_logged = False
            # No per-gate overrides: the historical `max(pct) >= threshold`
            # test, on absolute headroom. With overrides, policy headroom
            # crosses the same line when ANY gate reaches its own threshold.
            if self._decision_gates.overrides:
                utilization_over = (
                    active_policy is not None
                    and (100.0 - active_policy) >= settings.threshold
                )
            else:
                utilization_over = (100.0 - active_headroom) >= settings.threshold
            if not utilization_over:
                # Home below its gates: consume-first must not nudge off it,
                # or it would flap with the return-home rule.
                if settings.strategy != "consume-first" or current == home_num:
                    self._emit(self._below_threshold_event(usage.get(current), active_headroom))
                    return TickOutcome.NO_ACTION
                # consume-first: below the threshold we still proactively move to
                # whichever account's weekly window resets soonest, to burn the
                # most-perishable quota first. Candidate selection decides whether
                # a sooner-resetting account with room actually exists.
                trigger = "consume-first"
            else:
                trigger = "at-limit" if active_headroom <= 0 else "proactive"
        else:
            if usage.get(current) == USAGE_TOKEN_EXPIRED:
                # Expired and the refresh could not complete this pass (lock
                # contention, unattributable lineage, failed persist, or the
                # row's failure backoff gating the fetch). The locked-refresh
                # path retries on later passes — no quota burn, nothing to
                # switch for yet; crawl slowly instead of burning failover
                # ticks (Finding 2 of the usage-lapse investigation).
                now = self.clock()
                if self._idle_hold_since is None:
                    self._idle_hold_since = now
                # The grace is anchored to the last network failure's
                # backoff_until: a failure record alone writes it (a deferred
                # pass leaves it), so repeated failures push the anchor and
                # deferred passes cannot stretch the window.
                network = False
                if (
                    active_entry is not None
                    and active_entry.last_error == "network"
                    and active_entry.backoff_until is not None
                ):
                    self._idle_hold_since = max(
                        self._idle_hold_since,
                        min(now, active_entry.backoff_until),
                    )
                    network = now - self._idle_hold_since <= IDLE_HOLD_MAX_S
                if network and not self._network_outage_logged:
                    _logger.info(
                        "Active token expired and the refresh could not "
                        "reach the network; holding until it returns"
                    )
                self._network_outage_logged = network
                if now - self._idle_hold_since <= IDLE_HOLD_MAX_S:
                    self._unhealthy_ticks = 0
                    self._idle_hold_slow = True
                    self._emit(
                        NoSwitchEvent(
                            reason="active-idle",
                            detail=(
                                "token expired and the refresh cannot reach "
                                "the network; resumes when it returns"
                                if network
                                else "token expired while Claude Code is "
                                "idle; resumes on next use"
                            ),
                        )
                    )
                    return TickOutcome.NO_ACTION
                # Held far longer than any idle nap should need — likely a
                # dead refresh token with an *active* user. Fall through to
                # normal unhealthy counting so failover can still happen.
                _logger.warning(
                    "Active token expired and owned for over %.0f minutes; "
                    "resuming unhealthy counting (dead refresh token?)",
                    IDLE_HOLD_MAX_S / 60,
                )
            else:
                self._idle_hold_since = None
            self._unhealthy_ticks += 1
            if self._unhealthy_ticks < settings.unhealthy_ticks:
                self._emit(
                    NoSwitchEvent(
                        reason="active-usage-unknown",
                        detail=(
                            f"{self._unhealthy_ticks}/{settings.unhealthy_ticks} "
                            "before failover"
                        ),
                    )
                )
                return TickOutcome.NO_ACTION
            trigger = "failover"

        decided_now = self.clock()
        if trigger in (
            "proactive", "consume-first", "active-stale"
        ) and self._in_cooldown(state, now=decided_now):
            self._emit(NoSwitchEvent(reason="cooldown"))
            return TickOutcome.NO_ACTION

        # -- candidate selection ------------------------------------------
        candidates = [
            num
            for num in self.switcher.switchable_account_numbers()
            if num != current and num not in quarantined
        ]
        oauth_candidates = [
            n for n in candidates if self.switcher.account_kind_for(n) != "api_key"
        ]
        # The no-return bar itself lives in `_rank` below: it is a statement
        # about the CHOICE, so it belongs where the choice is made rather than
        # in this census of what exists. See `_no_return_account` for the
        # incident, the scoping, and the release.
        api_key_candidates = (
            [n for n in candidates if self.switcher.account_kind_for(n) == "api_key"]
            if settings.include_api_key_accounts
            else []
        )
        if trigger == "active-stale" and not oauth_candidates:
            # No OAuth peer to measure: staying, as "nothing to do", whether
            # or not the store still serves the last reading, so the outcome
            # does not change when that reading's window resets. An API-key
            # account is the last resort for an account that must be left,
            # which this is not.
            return self._stay_blind(usage.get(current), active_headroom, active_entry)
        if (
            trigger == "consume-first"
            and not oauth_candidates
            and active_headroom is not None
        ):
            # Healthy below-threshold account with no OAuth peer to compare
            # against — the same state `best` reports as below-threshold
            # NO_ACTION before ever reaching candidate selection. API-key
            # candidates don't change the outcome: they have no weekly window
            # to consume, so a consume-first nudge never targets them. Keep
            # the exit-code contract identical across strategies: cron
            # wrappers keying on BLOCKED must not see false "blocked" from
            # the flag alone.
            self._emit(self._below_threshold_event(usage.get(current), active_headroom))
            return TickOutcome.NO_ACTION
        if not oauth_candidates and not api_key_candidates:
            # Won't change until the user adds/recovers an account — no point
            # re-polling at full cadence.
            self._blocked_wait_long = True
            self._emit(NoSwitchEvent(reason="no-candidates"))
            self._emit_switch_blocked(
                trigger, "no-candidates", active_ref, usage.get(current), headroom.get(current),
                [
                    f"#{n} {'quarantined' if n in quarantined else 'api-key'}"
                    for n in self.switcher.switchable_account_numbers()
                    if n != current
                ],
            )
            return TickOutcome.BLOCKED

        consume_first = settings.strategy == "consume-first"

        def _rank_tier(**kw):
            """Rank with the no-return bar, and WITHOUT it if that empties AND
            the barred account is a different proposition from the one we left.

            Emptiness alone cannot be the release. On two accounts there is
            exactly one candidate, so barring it ALWAYS empties the list —
            measured, sweeping active x barred headroom x both reset shapes,
            `n=2 barred-rank EMPTY=320 NONEMPTY=0`. An emptiness-only release
            therefore fires every tick and the bar is inert at the fleet size
            the flap was reported on: pcts 92/92, resets 500h/400h, 60 ticks
            gave `[1, 2, 1, 2]` with the bar on and the identical `[1, 2, 1, 2]`
            with `lastSwitchFrom` popped every tick.

            "BARRING LEAVES NOTHING" AND "WE ARE FLAPPING" ARE DIFFERENT
            STATES, and at n=2 they are always the same state — which is how
            one swallowed the other. The ranking cannot separate them: it sees
            only the present, and both look like an empty list. What separates
            them is WHY the ranking flipped. Traced at each leg of that walk:

                t8   1->2   left 1 holding 4.0 pts, 500h out
                t20  2->1   account 1 still 4.0 pts, still 500h out
                t22  1->2   account 2 still 2.0 pts, still 400h out

            Every return won because the ACTIVE burned down, never because the
            target recovered. So the release asks the one question the ranking
            cannot: is the account we left better than when we left it?

            ON BOTH AXES THE RANKING USES, and with the margins it already
            uses — ``SPENT_HEADROOM_PCT`` of headroom (below that an edge is
            under two poll intervals of work) or ``RECOVERY_HYSTERESIS_S``
            sooner. An account's headroom rises only when a window rolls over
            and its binding reset only moves nearer when a nearer window
            starts binding, so both are real events rather than the boundary
            crossings burn manufactures for free.

            Emptiness still decides whether to ASK. Where the bar leaves a
            real alternative it simply applies, so a fleet with somewhere else
            to go is untouched by any of this.

            Cheap: the retry runs only when the barred list came back empty,
            which is the tick that was about to do nothing anyway.
            """
            if trigger == "active-stale":
                # Its own landing rule, and no no-return bar: the account
                # this engine left qualifies again only once it has been
                # read anew, which is what the bar would otherwise ask.
                return (
                    self._rank_verified_landings(
                        oauth_candidates=kw["oauth_candidates"],
                        entries=entries, usage=kw["usage"],
                        headroom=kw["headroom"], policy=kw["policy"],
                        settings=kw["settings"], now=kw["now"],
                    ),
                    True,
                    None,
                )
            # Recomputed per snapshot, never once per tick: the consume-first
            # two-phase commit replaces `headroom` and `active_headroom` and
            # re-ranks, and the ratio release consumes exactly those two
            # values. Computed once, the bar answered from a snapshot the
            # ranking had already thrown away — `left=20 active=30` bars,
            # `left=90 active=10` releases, and phase 2 is where that flips.
            recovered = self._left_account_recovered(
                state,
                kw["usage"],
                kw["headroom"],
                kw["active_headroom"],
                kw["settings"],
                kw["now"],
                kw["current"],
                entries=entries,
            )
            no_return = self._no_return_account(
                trigger,
                state,
                kw["headroom"],
                kw["active_headroom"],
                recovered,
                kw["settings"],
                kw["current"],
                kw["usage"],
            )
            ranked = self._rank_candidates(no_return=no_return, **kw)
            if no_return is not None and not ranked[0] and recovered:
                unbarred = self._rank_candidates(no_return=None, **kw)
                if unbarred[0]:
                    return unbarred
            return ranked

        standby = {num for num, _ in self.switcher.standby_accounts()}

        def _rank(**kw):
            """Rank regular accounts first, standby ones only behind them.

            A regular account with room always wins, at the at-limit and
            failover escapes too. A below-the-line consume-first nudge never
            targets a standby account.
            """
            cands = kw["oauth_candidates"]
            if not standby.intersection(cands):
                return _rank_tier(**kw)
            regular = _rank_tier(**{**kw, "oauth_candidates": [n for n in cands if n not in standby]})
            reserve = _rank_tier(**{**kw, "oauth_candidates": [n for n in cands if n in standby]})
            if trigger == "consume-first":
                # A readable reserve still makes this a healthy hold, not a blind one.
                return regular[0], regular[1] or reserve[1], regular[2]
            return regular[0] + reserve[0], regular[1] or reserve[1], regular[2]

        if trigger == "active-stale":
            # The landing must be measured in this pass, and an idle peer is
            # otherwise read every five to ten minutes. Asked for only now,
            # once the count and the cooldown allow a move, so the ticks
            # spent waiting keep every peer on its own poll plan. The active
            # row is left to its own backoff.
            self._check_stop()
            entries = self.switcher.usage_entries_by_account(
                fetch={
                    n for n in oauth_candidates
                    if not _parked_exhausted(
                        entries.get(n), usage.get(n), self._models,
                        self._windows, self.clock(),
                    )
                }
            )
            decided_now = self.clock()
            if not _active_reading_blind(entries.get(current), decided_now):
                # Another surface read the active account while this tick
                # ran. The reason to leave is gone; the next tick decides on
                # the new reading.
                self._unhealthy_ticks = 0
                self._emit(
                    NoSwitchEvent(
                        reason="active-usage-refreshed",
                        detail="read again during this check",
                    )
                )
                return TickOutcome.NO_ACTION
            usage = self._decision_usage(entries)
            headroom = _headroom_by_account(usage, self._models, self._windows)
            policy = self._policy_headroom_map(usage, headroom)
            active_headroom = headroom.get(current)

        ordered, any_known, active_reset_ts = _rank(
            trigger=trigger,
            consume_first=consume_first,
            oauth_candidates=oauth_candidates,
            usage=usage,
            headroom=headroom,
            policy=policy,
            current=current,
            active_headroom=active_headroom,
            settings=settings,
            now=decided_now,
        )

        if trigger == "active-stale" and not ordered:
            return self._stay_blind(usage.get(current), active_headroom, active_entry)

        if trigger == "consume-first" and ordered:
            # Two-phase commit: the provisional pick may have ridden a
            # snapshot up to CANDIDATE_MAX_INTERVAL_S stale — consume-first
            # decides below the threshold, where the collector only escalates
            # inside the ESCALATION_MARGIN_PCT band (flat-traffic invariant).
            # A switch is imminent, so spend the fetches now and re-decide on
            # fresh data.
            # reserve() serves just-fetched accounts from the store, so this
            # is cheap in-tick and plan-bounded across ticks. The trigger is
            # deliberately NOT re-classified if the fresh active crossed the
            # threshold: a still-qualifying sooner target switches anyway,
            # and otherwise the next tick escalates normally and escapes.
            self._check_stop()
            entries = self.switcher.usage_entries_by_account(
                fetch={current, *candidates}
            )
            usage = self._decision_usage(entries)
            headroom = _headroom_by_account(usage, self._models, self._windows)
            policy = self._policy_headroom_map(usage, headroom)
            active_headroom = headroom.get(current)
            decided_now = self.clock()
            ordered, any_known, active_reset_ts = _rank(
                trigger=trigger,
                consume_first=consume_first,
                oauth_candidates=oauth_candidates,
                usage=usage,
                headroom=headroom,
                policy=policy,
                current=current,
                active_headroom=active_headroom,
                settings=settings,
                now=decided_now,
            )

        if not ordered and api_key_candidates and trigger != "consume-first":
            # Last resort when we must move: metered API-key accounts
            # (unmeasurable headroom). Never for a below-threshold consume-first
            # nudge — those API-key accounts have no weekly window to consume.
            ordered = api_key_candidates

        fallback = self._account_slot(settings.credit_fallback, "autoswitch.creditFallback")
        if (
            current == fallback
            and parked_on == current
            and trigger in ("at-limit", "proactive")
            and _spend_has_room(
                usage.get(current),
                allow_unlimited=settings.credit_fallback_allow_unlimited,
            )
        ):
            # Parked on paid credits: leave only for a peer with real room,
            # not a sliver that sends us straight back.
            bar = settings.threshold - settings.hysteresis_pct
            ordered = [
                n for n in ordered
                if policy.get(n) is not None and 100.0 - policy[n] < bar
            ]
            if not ordered:
                self._emit(
                    NoSwitchEvent(
                        reason="on-credit-fallback",
                        detail="using extra-usage credits until another account has room",
                    )
                )
                return TickOutcome.NO_ACTION
        elif (
            not ordered
            and trigger == "at-limit"
            and active_headroom is not None
            and active_headroom <= 0
            and fallback in oauth_candidates
            and all(
                headroom.get(n) is not None and headroom[n] <= 0
                for n in oauth_candidates
            )
            and _spend_has_room(
                usage.get(fallback),
                allow_unlimited=settings.credit_fallback_allow_unlimited,
            )
            # A weeklyCaps cap is not the limit: its real quota comes first.
            and self._uncapped_spent(entries.get(fallback))
        ):
            # Every account is spent: paid credits beat waiting for a reset.
            ordered, trigger = [fallback], "credit-fallback"

        if not ordered:
            if not any_known:
                # No candidate readable this tick — true for every strategy,
                # and must not be dressed up as a consume-first hold.
                self._emit(
                    NoSwitchEvent(
                        reason="no-comparison",
                        detail="no candidate has readable usage",
                    )
                )
                self._emit_switch_blocked(
                    trigger, "no-comparison", active_ref, usage.get(current), headroom.get(current),
                    _candidate_readings(oauth_candidates, headroom),
                )
                return TickOutcome.BLOCKED
            if trigger == "consume-first":
                # Below the threshold and healthy: staying put is a correct
                # outcome, never a block. Distinguish *why* nothing qualified
                # so an opted-in user can see the strategy working (or inert).
                if active_reset_ts is None:
                    # The strictly-sooner filter skips every candidate when the
                    # active account's weekly reset is unknown — without this
                    # reason the strategy would look enabled while doing
                    # nothing, with no way to tell.
                    self._emit(
                        NoSwitchEvent(
                            reason="reset-unknown",
                            detail=(
                                "active account's weekly reset time is "
                                "unknown; consume-first is idle until it "
                                "is reported"
                            ),
                        )
                    )
                    return TickOutcome.NO_ACTION
                # Covers both "everyone resets later" and "sooner ones have no
                # room" — don't claim the active account resets first when the
                # real story may be exhausted candidates.
                self._emit(
                    NoSwitchEvent(
                        reason="already-consuming-soonest",
                        detail="no sooner-resetting account with room to spare",
                    )
                )
                return TickOutcome.NO_ACTION
            # "All exhausted" (and its bounded reset-aware sleep) only when it's
            # literally true: every candidate's usage is known and at its
            # limit. A candidate that merely failed the proactive hysteresis
            # gate, or one whose usage is unreadable this tick, can become
            # viable at any moment — and the active account can hit 100% and
            # need the at-limit escape — so those keep the normal cadence.
            candidate_headrooms = [headroom.get(n) for n in oauth_candidates]
            truly_exhausted = all(
                h is not None and h <= 0 for h in candidate_headrooms
            )
            if not truly_exhausted:
                self._emit(
                    NoSwitchEvent(
                        reason="no-qualifying-candidate",
                        detail=(
                            "no candidate is below the threshold and better "
                            "than the active account by the hysteresis "
                            "margin, or usage is unreadable this tick"
                        ),
                    )
                )
                self._emit_switch_blocked(
                    trigger, "no-qualifying-candidate", active_ref, usage.get(current),
                    headroom.get(current), _candidate_readings(oauth_candidates, headroom),
                )
                return TickOutcome.BLOCKED
            self._blocked_wait_long = True
            earliest = self._earliest_recovery(usage)
            if earliest is not None:
                self._sleep_until_ts = earliest.timestamp() + RESET_SLACK_S
            self._emit(
                AllExhaustedEvent(
                    earliest_reset_at=(
                        earliest.isoformat().replace("+00:00", "Z")
                        if earliest
                        else None
                    )
                )
            )
            return TickOutcome.BLOCKED

        # -- freshen + switch ----------------------------------------------
        # The departure snapshot of the account we are leaving, taken from the
        # SAME `usage`/`headroom` the ranking just decided on — for
        # consume-first that is the phase-2 refetch, not the stale one.
        left_snapshot = (
            active_headroom,
            _binding_recovery_ts(
                usage.get(current), self._models, decided_now, self._windows,
                self._active_gates(),
            ),
        )
        transient_failure = False
        systemic = ""
        skipped: list[str] = []
        for num in ordered:
            # Between candidates: each freshen can take a refresh POST.
            self._check_stop()
            email = self.switcher.account_email(num)
            if trigger == "consume-first":
                # The phase-2 refetch is best-effort: the collector refuses
                # accounts in failure backoff or claimed by a concurrent
                # poller, which then serve their stored entries. Consume-first
                # is opportunistic, not an escape — never act on stale data
                # or slide to a worse-ranked target; hold and retry next tick.
                entry = entries.get(num)
                now = self.clock()
                # A held reading counts too: nothing here may refetch it, and
                # the store trusts it until the hold ends.
                if entry is None or not (entry.fresh(now) or entry.held(now)):
                    self._emit(
                        NoSwitchEvent(
                            reason="stale-usage",
                            detail=(
                                f"account {num} usage could not be refreshed "
                                "this tick (backoff or a concurrent poller); "
                                "retrying"
                            ),
                        )
                    )
                    return TickOutcome.NO_ACTION
            if self.dry_run:
                # Dry-run stops at the decision: no token refresh, no
                # quarantine writes — freshening is a mutation.
                return self._perform(num, email, trigger, left_snapshot)
            status = self._freshen_target(num, email)
            if self._stop.is_set():
                # Before the status branches: the last candidate has no next
                # pass to notice the stop.
                if status == "identity-conflict":
                    # Still recorded: only this refresh can tell, and the
                    # saved token would pass the next engine's check.
                    self._quarantine(num, email, "identity-conflict", self._refused_fp)
                raise _EngineStopped()
            if status == "identity-conflict":
                # The slot's credential is alive but belongs to a different
                # account — switching onto it would silently run the wrong
                # account. Quarantine (auto-released once the slot holds its
                # own account's login again).
                self._quarantine(num, email, "identity-conflict", self._refused_fp)
                skipped.append(f"#{num} {status}")
                continue
            if status == "invalid_grant":
                self._quarantine(num, email, "invalid_grant", self._refused_fp)
                skipped.append(f"#{num} {status}")
                continue
            if status == "transient":
                transient_failure = True
                continue
            if status in _SYSTEMIC_STATUSES:
                # ONE cause is reported, so it must be the one worth acting
                # on. Assigning unconditionally made it the LAST candidate's,
                # and `consume-busy` clears itself on the next pass while the
                # other two need a human — unset an env var, chase a rejected
                # client_id. So a busy slot sorting after an unmirrored one
                # named the harmless cause and hid the real one: exactly the
                # "reads as intermittent, nothing names it" trap these kinds
                # were split out of "transient" to escape.
                if not systemic or _SYSTEMIC_STATUSES.index(
                    status
                ) < _SYSTEMIC_STATUSES.index(systemic):
                    systemic = status
                continue
            if status in (
                "skip-live-session", "skip-unreadable-session", "skip-live-login"
            ):
                skipped.append(f"#{num} {status}")
                continue
            try:
                outcome = self._perform(num, email, trigger, left_snapshot)
            except TargetSlotError as exc:
                self._emit(
                    ErrorEvent(
                        message=f"Account-{num} ({email}) cannot be switched to: {exc}"
                    )
                )
                skipped.append(f"#{num} unusable")
                continue
            if outcome is TickOutcome.SWITCHED:
                # Keep the spent count until this account returns unknown.
                self._unknown_departure = (
                    current if trigger == "failover" and usage.get(current) is None else None
                )
            return outcome

        if systemic or transient_failure:
            self._emit(
                ErrorEvent(
                    message="could not freshen: " + _SYSTEMIC_MESSAGES[systemic]
                    if systemic
                    else "could not freshen any candidate (network?)",
                    transient=True,
                )
            )
            return TickOutcome.ERROR
        self._emit(NoSwitchEvent(reason="no-viable-target"))
        self._emit_switch_blocked(
            trigger, "no-viable-target", active_ref, usage.get(current), headroom.get(current),
            skipped,
        )
        return TickOutcome.BLOCKED

    def _account_slot(self, value: str | None, key: str) -> str | None:
        """Slot that an account setting (``autoswitch.homeAccount``,
        ``autoswitch.creditFallback``) names among the accounts auto may use.

        The value is ``email|organizationUuid``; ``email|`` means a personal
        account. A hand-edited plain email (no ``|``) matches any org and only
        counts when it names one slot; an
        unknown, ambiguous, removed or disabled account reads as unset.
        """
        raw = (value or "").strip().lower()
        if not raw:
            return None
        email, pinned, org = raw.partition("|")
        data = self.switcher._get_sequence_data() or {}
        accounts = data.get("accounts", {})
        matches = [
            num
            for num in self.switcher.switchable_account_numbers()
            if num == raw
            or (
                self.switcher.account_email(num).lower() == email
                and (
                    not pinned
                    or (accounts.get(num, {}).get("organizationUuid") or "").lower()
                    == org
                )
            )
        ]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1 and raw not in self._slot_warned:
            self._slot_warned.add(raw)
            _logger.warning(
                "%s %r matches several accounts; "
                "re-run 'ccswap config set %s <num>'",
                key, value, key,
            )
        return None

    def _home_blocked(self, status: str | None) -> None:
        """Say why a due return did not happen, once per change of reason."""
        if status != self._home_block_status and status is not None:
            self._emit(NoSwitchEvent(reason="home-blocked", detail=status))
        self._home_block_status = status

    def _try_return_home(
        self,
        home: str,
        current: str,
        settings: AutoSwitchSettings,
        state: dict,
        entries: dict,
        usage: dict,
        headroom: dict,
        policy: dict,
    ) -> TickOutcome | None:
        """Switch back to the home account once it is below every gate by the
        hysteresis margin. None means no return this tick; the normal flow
        runs."""
        if self.switcher.account_kind_for(home) == "api_key":
            return None
        bar = settings.threshold - settings.hysteresis_pct

        def recovered(h: float | None, p: float | None) -> bool:
            return h is not None and p is not None and (100.0 - p) < bar

        if not recovered(headroom.get(home), policy.get(home)):
            self._home_blocked(None)
            return None
        now = self.clock()
        if self._in_cooldown(state, now=now):
            return None
        # Re-read home only when its own poll plan is due; otherwise a blocked
        # return would refetch it every tick. No age check: a reading older
        # than STALE_OK_S is already unknown, so it never reaches this line.
        stored = entries.get(home)
        # A held reading (``ccswap import-usage --hold``) is not due: nothing
        # may refetch it, and the store trusts it until the hold ends.
        due = stored is None or (
            not stored.held(now)
            and (stored.next_poll_at is None or now >= stored.next_poll_at)
        )
        if due:
            self._check_stop()
            stored = self.switcher.usage_entries_by_account(fetch={home}).get(home)
            if stored is None or not stored.fresh(self.clock()):
                return None
            fresh_usage = self._decision_usage({home: stored})
            fresh_headroom = _headroom_by_account(
                fresh_usage, self._models, self._windows
            )
            fresh_policy = self._policy_headroom_map(fresh_usage, fresh_headroom)
            if not recovered(fresh_headroom.get(home), fresh_policy.get(home)):
                self._home_blocked(None)
                return None
        # A refresh failed since home's last success: the store can keep a
        # 429-frozen figure trusted, and returning on it re-enters the blind
        # account the engine just left as `active-stale`.
        if stored is None or stored.consecutive_failures:
            return None
        email = self.switcher.account_email(home)
        left = (
            headroom.get(current),
            _binding_recovery_ts(
                usage.get(current), self._models, now, self._windows,
                self._active_gates(),
            ),
        )
        if not self.dry_run:
            self._check_stop()
            status = self._freshen_target(home, email)
            if status != "identity-conflict":
                self._check_stop()
            if status == "identity-conflict" or status == "invalid_grant":
                self._quarantine(home, email, status, self._refused_fp)
                return None
            if status != "ok":
                self._home_blocked(status)
                return None
        try:
            outcome = self._perform(home, email, "home", left)
        except TargetSlotError as exc:
            # The normal flow still has to guard the active account.
            self._home_blocked(f"cannot be switched to: {exc}")
            return None
        self._home_blocked(None)
        return outcome

    def _no_return_account(
        self,
        trigger: str,
        state: dict,
        headroom: dict[str, float | None],
        active_headroom: float | None,
        recovered: bool,
        settings: AutoSwitchSettings,
        current: str | None = None,
        usage: dict[str, dict | str | None] | None = None,
    ) -> str | None:
        """The account this engine most recently left, while it is still barred.

        NEVER UNDO THE PREVIOUS MOVE. Each anti-flap gate is one-way on its own
        axis, but the axis is a property of the pair's STATE and burn changes
        that state: the ratio gate is relative (`h >= active x 2`) and the
        spent gate absolute (`active <= 3.0`), so a burning pair crosses the
        boundary repeatedly and each crossing re-opens a move. Measured, both
        resets past the horizon, only the active burning: `[1, 2, 1, 2]` where
        base makes one move.

        SCOPED like every sibling gate — `at-limit` and `failover` skip the
        anti-flap gates by design. Unscoped this stranded a 2-account fleet on
        an exhausted active with the peer at 0%.

        AND SCOPED TO THE ENGINE'S OWN LANDING (`lastSwitchTo == current`).
        The bar refuses to undo THIS ENGINE'S last move; once the user
        switches by hand the engine is no longer sitting where it put itself
        and that move is already undone, so the bar protects nothing and
        merely withholds the fleet's best account. Reproduced: engine 1 -> 2,
        user 2 -> 3 by hand, account 1 on 4 pts still barred against an
        active on 2, every reset far out, no release leg reachable — the
        `not recovered` return below fires before the ratio leg is read, and
        `recovered` is False because account 1 was 4 pts at departure too.
        The engine then holds the worse account until the at-limit escape.
        Both sides are `str`-normalised: `lastSwitchTo` is a `str` from
        `_perform` and `lastSwitchFrom` an `int` from `account_ref`. A state
        record written before `lastSwitchTo` existed has no such key and
        cannot prove the engine moved away, so it KEEPS the bar — the same
        conservative reading this module gives every other missing field, and
        the only one that does not silently drop the anti-flap bound for an
        upgrade cycle.

        RELEASED when the account we left now beats us by the same ratio the
        anti-flap margin uses: that is not the flip this bars, it is a move the
        outbound leg would have made on its own merits — BUT ONLY IF IT HAS
        ACTUALLY RECOVERED. The ratio compares against the ACTIVE, and the
        active burns, so ungated it comes true on a target that has done
        nothing. Measured on the cited walk, the barred account held 4.0 pts at
        departure and 4.0 pts at every return; the ratio fired purely because
        the active fell to 2.0, which is the flap arriving through the release
        instead of through the ranking. `recovered` is that gate, computed once
        per snapshot by `_left_account_recovered` and shared with the
        leaves-nothing retry in `_rank` so the two cannot disagree.

        ONE EXCEPTION LIVES IN `_rank_candidates`, not here. In consume-first,
        once every account is past the threshold, a weekly pair whose quota
        resets sooner than the active's may be returned to on a proactive or
        consume-first leg. Reset order does not move with burn, so the leg back
        to the later reset never qualifies and there is no flap to bar. An
        account we left that resets LATER stays barred.

        THE LEAVES-NOTHING RELEASE IS NOT HERE. It used to be, and it was
        rewritten twice for the same reason both times: this function cannot
        see the gates that decide. `lastSwitchFrom` is rewritten only by a
        successful switch — the one thing the bar prevents — so a bar that
        empties the ranking is permanent, and each attempt to predict emptiness
        landed one gate short of the ranking loop:

            all(n == barred ...)              "does another account EXIST"
            (headroom.get(n) or 0.0) > 0.0    "is another account not at its limit"

        The loop also applies the threshold, `h >= active x HORIZON_HEADROOM_
        RATIO`, the spent fallback's `h >= active` plus a sooner reset, and the
        recovery hysteresis. A third account on ONE point clears both
        predicates above and none of those, so the n=2 stall came back at n>=3
        and then again one point up. Measured: barred peer 3.5 pts / back in
        10h, active 2 pts / 500h out, third 1 pt — 30 ticks all BLOCKED, and
        the same fleet with `lastSwitchFrom` popped switches on the first.

        `_rank` now ASKS the ranking instead: it ranks with the bar, and
        re-ranks without it when the result is empty. That is exact by
        construction, covers the recovery axis this predicate never could, and
        cannot be one gate behind because it is not a separate copy of the
        gates.

        EMPTINESS ALONE IS NOT THE RELEASE, though — see `_rank`. At n=2 the
        barred ranking is always empty, so an emptiness-only retry is a no-op
        at exactly the fleet size the flap was reported on. Both the retry and
        the ratio above are gated on `recovered`, which is the one question the
        ranking cannot answer: is this a different account from the one we
        left, or only a different active?
        """
        came_from = state.get("lastSwitchFrom")
        if trigger not in ("proactive", "consume-first") or came_from is None:
            return None
        # Only while we are still standing where that switch put us. A manual
        # switch away already undid the move, so there is nothing left to
        # refuse to undo. `str` on both sides: `lastSwitchTo` is written from
        # `_perform`'s `number: str`, `lastSwitchFrom` from `account_ref`'s
        # `number: int`, and an int/str mismatch here would disarm the bar
        # everywhere rather than only after a hand switch.
        landed_on = state.get("lastSwitchTo")
        if landed_on is not None and current is not None:
            if str(landed_on) != str(current):
                return None
        # No membership check on `oauth_candidates`: the loop compares
        # `num == no_return` while iterating that same list, so naming an
        # account that is not in it bars nothing. The check was a no-op and
        # nothing killed it under mutation.
        barred = str(came_from)
        if not recovered:
            return barred        # the ratio below burns true on its own; see above
        left_headroom = headroom.get(barred)
        if left_headroom is not None:
            if active_headroom is not None:
                if left_headroom >= active_headroom * HORIZON_HEADROOM_RATIO:
                    return None               # beats us outright; not a flip
            elif (
                settings is not None
                and self._clears_gates(
                    (usage or {}).get(barred), left_headroom, settings.threshold
                )
            ):
                # An unreadable active must not be silently scored as "the
                # peer does not beat it" -- same landing-eligible fallback
                # `_left_account_recovered` uses when it, too, has no active
                # to compare against.
                return None
        return barred

    def _left_account_recovered(
        self,
        state: dict,
        usage: dict[str, dict | str | None],
        headroom: dict[str, float | None],
        active_headroom: float | None,
        settings: AutoSwitchSettings,
        now: float,
        current: str | None = None,
        # The tick's entries, for the one departure that is judged on more
        # than a decision value (`active-stale`, below).
        entries: Mapping[str, UsageEntry] | None = None,
    ) -> bool:
        """Is the account we left a better proposition than when we left it?

        This is the release the bar needs and the ranking cannot supply. A bar
        that leaves nothing is a stall, but "leaves nothing" is also what every
        flap looks like on two accounts, so lifting on emptiness alone lifts
        always. The distinction is not in the present state — it is between the
        present and the moment of departure, which is why `_perform` records
        that moment (`leftHeadroom` / `leftRecoveryAt`) alongside
        `lastSwitchFrom`.

        Measured on the walk this guard exists for, the barred account was
        IDENTICAL at every return — same headroom, same reset — and only the
        active had changed. That is the flap: the ranking flipped underneath a
        target that did nothing.

        FAILOVER FIRST, before any leg reads the active — checked ahead of
        dominance, because dominance-first starves this branch:
        `test_a_failover_departure_does_not_disarm_the_bar` broke on its
        FIRST tick the instant the active fell far enough for `4.0 > active
        x 2` to go true (measured at active=1.8, one fifth of a point past
        the boundary this branch's own sibling test already sits on).
        A `(None, None)` snapshot means severity was genuinely unmeasured at
        departure — there is no `leftHeadroom` to diff against and never was
        — so the two signals that do not depend on the active's LIVE state
        are (1) whether the peer, right now, would itself be a healthy place
        to land: `h > 100 - settings.threshold`, the same "would the ranking
        accept this as a landing spot" test `_rank_candidates` already runs
        (`:1617`) on every candidate, reused rather than inventing a fresh
        constant; and (2), when the landing floor cannot answer, whether the
        peer's own binding reset is meaningfully sooner than the active's.
        The landing floor is the exact complement of
        `_every_account_above_threshold`, so it is UNSATISFIABLE whenever
        the
        fleet is all-spent — the recovery leg is what keeps the hold from
        becoming unconditional in exactly that regime. Neither leg can tell
        "genuinely recovered" from "was already this good" — there is
        nothing recorded to tell them apart. Measured which side the landing
        floor should land on: sweeping mutations of this same leg for the
        ordinary path showed an absolute floor is silently reintroducible
        with a green suite, so this is not free of that risk either — the
        difference is this constant is `settings.threshold`, not a
        hardcoded number, so a
        user's OWN policy decides how conservative the hold is, and it moves
        when they change it (pinned directly, below). Deliberately MORE
        conservative than the ordinary path below: a peer sitting at 4 points
        held through the whole walk that broke a bare dominance leg, with no
        upper bound short of the peer crossing the threshold itself OR its
        binding reset pulling meaningfully ahead of the active's. Bounded,
        not permanent — at-limit still escapes untouched
        (`_no_return_account` scopes this trigger out entirely), and the
        recovery leg means the bound is no longer just "the active reaches
        its own hard limit": a peer that resets first releases the hold on
        its own schedule, without the active ever needing to burn down to it.

        THE ORDINARY PATH HAS A REAL BASELINE (`leftHeadroom` is a number,
        not null), so it gets three legs, checked in this order, each with
        the margin its axis already uses. Burn cannot manufacture any of
        them: headroom rises only when a window rolls over, the ratio needs
        the active to lose more than half its remaining headroom AND clear
        an extra `SPENT_HEADROOM_PCT` on top, and the binding reset moves
        nearer only when a nearer window starts binding.

          dominance   `> active x HORIZON_HEADROOM_RATIO + SPENT_HEADROOM_PCT`
                      against the ACTIVE. A peer moved AWAY from for a reason
                      other than headroom (e.g. consume-first's reset
                      ordering) can dominate the active from the moment it
                      was left, and self-improvement against its own
                      departure baseline never fires for an account that had
                      nothing to improve on. The `+SPENT_HEADROOM_PCT` on top
                      of the bare ratio is what the bare ratio misses:
                      measured on this branch's own flap fleet (peer frozen
                      4.0 pts, active burning 98.0% -> 98.4%), it flips
                      true at active=1.8 pts purely because the active kept
                      burning; the same walk with the margin added stays
                      false through active=1.6 and only opens once the active
                      is down to a genuine sliver (`x < 0.5`), which is the
                      at-limit escape's territory, not a return worth calling
                      anti-flap. `test_a_burn_walk_never_returns_to_what_it_
                      left` still settles with the margin in place — it makes
                      the boundary harder to cross, not impossible.
          headroom    `+SPENT_HEADROOM_PCT` against the DEPARTURE baseline
                      — below that an edge is under two poll intervals, the
                      same reason the spent band exists.
          recovery    `-RECOVERY_HYSTERESIS_S` against the DEPARTURE
                      baseline — the same margin the recovery axis ranks by
                      one gate later.

        NO SNAPSHOT MEANS RELEASE. State written before this field existed, or
        by a switch that never recorded one, carries no evidence either way —
        and of the two failure modes the permanent proactive lockout is the
        worse one, because it is persisted and survives a restart and a week of
        wall clock. Absence of evidence releases. This only gates the
        proactive/consume-first return; `_no_return_account` scopes at-limit
        and failover out of the bar by design, so either trigger still
        escapes the account untouched, and the next successful switch
        overwrites the snapshot outright.
        """
        came_from = state.get("lastSwitchFrom")
        if came_from is None:
            # Unreachable through `_no_return_account`, the only caller: it
            # returns `None` at its own `came_from is None` check before
            # `recovered` is ever read. Kept `True` (not load-bearing) so a
            # future direct caller gets "no evidence, release" rather than a
            # silent hold.
            return True
        barred = str(came_from)
        if "leftHeadroom" not in state:
            return True          # pre-upgrade record: genuinely no evidence
        h = headroom.get(barred)
        left_headroom = state.get("leftHeadroom")
        left_recovery = state.get("leftRecoveryAt")
        # A `consume-first` departure can ALSO write (None, None) -- the
        # same shape a real failover writes -- whenever the phase-2 refetch's
        # active row is unmeasurable for headroom but still has a known
        # weekly reset (the split shape `oauth.
        # build_usage_result` emits for `utilization: null` plus a
        # `resets_at`). Inferring "failover" from the two nulls then ran the
        # more permissive failover legs (landing floor + recovery-only) on
        # what was really an ordinary departure -- reachable on 32%+ of
        # swept fleets, both directions. `leftTrigger` records the actual
        # trigger so this never has to guess again; a record written before
        # this field existed has no such key, so fall back to the old
        # two-null inference for it (unchanged behaviour for pre-upgrade
        # state).
        left_trigger = state.get("leftTrigger")
        if left_trigger == "active-stale" and entries is not None:
            # Left because a 429 kept it from being read. Until a refresh of
            # it succeeds, the number it shows is the one that was not
            # trusted, however good it looks beside the active's.
            left = entries.get(barred)
            if left is None or left.consecutive_failures > 0:
                return False
        is_failover_snapshot = (
            # `active-stale` left with no baseline it trusted, like failover.
            left_trigger in ("failover", "active-stale")
            if left_trigger is not None
            else (left_headroom is None and left_recovery is None)
        )
        if is_failover_snapshot:
            # Failover: real departure, severity unmeasured at the time --
            # not absence of evidence, and there is no baseline to diff
            # against (that is exactly what "unmeasured" means), so this
            # cannot use the active's HEADROOM at all -- see docstring for
            # why reading the active's headroom here is wrong, and the walk
            # that proved it. Two legs, both read-only against CURRENT state
            # (no departure baseline exists to diff against):
            #
            #   landing   `h > 100 - settings.threshold` -- would the
            #             ranking accept this peer as a landing spot right
            #             now (`_rank_candidates`, :1636)?
            #   recovery  the peer's binding reset is meaningfully sooner
            #             than the ACTIVE's binding reset -- the same axis
            #             `_recovery_is_useful` switches to once headroom
            #             stops being informative. Needed because `landing`
            #             is the exact complement of `_every_account_above_
            #             threshold`: whenever the fleet is all-spent,
            #             `landing` is unsatisfiable by construction, no
            #             matter how soon the peer's own
            #             window resets, and that regime is precisely where
            #             the recovery axis is the one the engine trusts.
            #
            # Burn cannot fake the recovery leg: a reset moves nearer only
            # when a nearer window starts binding, never as a side effect
            # of the active spending down -- the failure mode a bare
            # dominance leg has, guarded directly in the mutation table.
            if self._clears_gates(usage.get(barred), h, settings.threshold):
                return True
            peer_recovery_ts = _binding_recovery_ts(
                usage.get(barred), self._models, now, self._windows,
                self._active_gates(),
            )
            active_recovery_ts = _binding_recovery_ts(
                usage.get(current), self._models, now, self._windows,
                self._active_gates(),
            )
            # The active's recovery must be a REAL measurement, not merely
            # "larger" -- `_binding_recovery_ts` returns `inf` for both
            # "never resets" and "we do not know" (no windows, no
            # `resets_at`, or a stale/past `resets_at`). Reading `inf` as
            # "never" here made `peer < inf - HYST` true for ANY finite
            # peer reset, releasing onto a peer arbitrarily far out on no
            # evidence. `math.isfinite` requires the active to have a
            # genuine, known reset before the comparison even runs --
            # unknown holds, exactly like unreadable already does on the
            # headroom axis.
            #
            # But two of the five `inf` states are ordinary shapes for an
            # active that is plainly alive and burning -- a `pct` reported
            # with no `resets_at`, or a `resets_at` already elapsed -- not
            # unknowns. Reading all five as "unknown, hold" pins the engine
            # on a near-spent active for up to a full window even when the
            # peer is back within `RECOVERY_HORIZON_S`, the
            # same constant this PR already uses for "near enough to
            # matter" (`_recovery_is_useful`). Requiring EITHER a known
            # active reset OR a peer inside that horizon keeps `isfinite`'s
            # intended release (a known active vs. an arbitrarily-far peer
            # still needs `isfinite`) while letting a near peer through
            # regardless of why the active's own reset reads `inf`.
            return (
                (
                    math.isfinite(active_recovery_ts)
                    or peer_recovery_ts - now <= RECOVERY_HORIZON_S
                )
                and peer_recovery_ts < active_recovery_ts - RECOVERY_HYSTERESIS_S
            )
        # Dominance over the ACTIVE, only reached once a real baseline is
        # confirmed to exist above -- a peer that was already miles ahead of
        # the active at departure (moved for a DIFFERENT reason -- e.g.
        # consume-first's reset ordering, not headroom) never "improves" on
        # its own baseline and would stall on self-improvement alone despite
        # dominating throughout.
        #
        # `active_headroom is None` means "we could not read the active this
        # tick" -- reachable through the consume-first two-phase commit,
        # which reassigns `active_headroom` from a fresh
        # refetch without re-classifying the trigger. That is a DIFFERENT
        # state from "readable, but does not dominate" and must not answer
        # the same way: fall back to the landing-eligible test the failover
        # branch above uses when IT has no baseline to compare against
        # either, rather than silently treating "unreadable" as "no
        # dominance".
        #
        # DEFENSIVE, not currently outcome-changing: measured exhaustively,
        # `active_headroom=None` on this path closes
        # BOTH of `_rank_candidates`'s gates before this leg is ever asked
        # (`_every_account_above_threshold` is False on a None active, and
        # the consume-first `active_reset_ts` gate is None too), so no
        # fleet shape has been found where this branch changes a `tick()`
        # outcome. Kept because the call IS reachable (confirmed via the
        # phase-2 refetch) and a future change to those gates could make it
        # live without anyone revisiting this function -- silently reading
        # None as "no dominance" would then be exactly the bug the
        # unreadable-active fallback was added for.
        if h is not None:
            if active_headroom is not None:
                if h > active_headroom * HORIZON_HEADROOM_RATIO + SPENT_HEADROOM_PCT:
                    return True
            elif self._clears_gates(usage.get(barred), h, settings.threshold):
                return True
        if (
            isinstance(left_headroom, (int, float))
            and h is not None
            and h >= min(left_headroom + SPENT_HEADROOM_PCT, 100.0)
        ):
            return True
        # `None` is the JSON-safe spelling of "unknown or already past", which
        # `_binding_recovery_ts` returns as `inf`: an account nobody can
        # schedule around. Moving off it onto a real reset IS the improvement.
        was = left_recovery if isinstance(left_recovery, (int, float)) else float("inf")
        return (
            _binding_recovery_ts(
                usage.get(barred), self._models, now, self._windows,
                self._active_gates(),
            )
            < was - RECOVERY_HYSTERESIS_S
        )

    def _blind_detail(
        self, usage_value, absolute_headroom: float | None, entry: UsageEntry | None
    ) -> str:
        """What the engine last knew of an active account that is
        ``_active_reading_blind``, for the events that explain a hold or a move."""
        binding = _binding_window(
            usage_value if isinstance(usage_value, dict) else None,
            self._models, self._windows, self._active_gates(),
        )
        if (
            absolute_headroom is None
            or binding is None
            or entry is None
            or entry.age_s is None
        ):
            return "no current reading, usage refresh rate-limited"
        return (
            f"{binding[0]} {pct_label(binding[1])}% read "
            f"{round(entry.age_s / 60)}m ago, usage refresh rate-limited"
        )

    def _stay_blind(
        self, usage_value, absolute_headroom: float | None, entry: UsageEntry | None
    ) -> TickOutcome:
        """Keep a blind active account for want of a measured landing.
        Staying is the decision, not a block: nothing measured is better."""
        self._emit(
            NoSwitchEvent(
                reason="no-verified-target",
                detail=(
                    f"{self._blind_detail(usage_value, absolute_headroom, entry)}; "
                    "staying: no other account has a recent reading with room "
                    "to spare"
                ),
            )
        )
        return TickOutcome.NO_ACTION

    def _rank_verified_landings(
        self, *, oauth_candidates: list[str], entries: Mapping[str, UsageEntry],
        usage: dict[str, dict | str | None], headroom: dict[str, float | None],
        policy: dict[str, float | None], settings: AutoSwitchSettings, now: float,
    ) -> list[str]:
        """Where an ``active-stale`` move may land, best first.

        The move is made because the active account cannot be measured, so
        the landing has to be: a reading that is ``_reading_verified``, below
        every one of its own gates, with the hysteresis margin of room under
        each (the room a ``consume-first`` landing needs, for the same
        reason: the cooldown this move starts must not hold the engine on an
        account about to cross). The active's stored number is not compared
        against, since it is the one figure here that is not a measurement.

        Ordered as the strategy orders a forced move: soonest weekly reset
        under ``consume-first``, else most room before the next gate.
        """
        by_reset = settings.strategy == "consume-first"
        ranked: list[tuple[tuple, str]] = []
        for num in oauth_candidates:
            h = headroom.get(num)
            if h is None or h <= 0 or not _reading_verified(entries.get(num), now):
                continue
            p = policy.get(num)
            if p is None:
                p = h
            # Room under the nearest gate: on the policy scale a gate trips
            # at ``100 - threshold``.
            room = p - (100.0 - settings.threshold)
            if room <= 0 or room < settings.hysteresis_pct:
                continue
            reset = _seven_day_reset_ts(usage.get(num), now)
            soonest = _reset_hour(reset) if reset is not None else float("inf")
            key = (soonest, -p) if by_reset else (-p,)
            ranked.append((key, num))
        # List order (sequence order) breaks ties.
        ranked.sort(key=lambda t: t[0])
        return [num for _, num in ranked]

    def _rank_candidates(
        self,
        *,
        trigger: str,
        consume_first: bool,
        oauth_candidates: list[str],
        no_return: str | None,
        usage: dict[str, dict | str | None],
        headroom: dict[str, float | None],
        policy: dict[str, float | None] | None = None,
        current: str,
        active_headroom: float | None,
        settings: AutoSwitchSettings,
        now: float,
    ) -> tuple[list[str], bool, float | None]:
        """Filter and rank OAuth candidates for this tick's trigger.

        Returns ``(ordered, any_known, active_reset_ts)``. Pure — no emits,
        no state writes — so the consume-first two-phase commit can run it
        twice per tick: on the stored snapshot to decide provisionally, then
        on the escalated refetch to re-verify before switching.
        """
        # consume-first ranks by soonest weekly reset; a proactive (below-
        # threshold) target must reset strictly sooner than where we are.
        active_reset_ts = (
            _seven_day_reset_ts(usage.get(current), now) if consume_first else None
        )
        # When NOTHING is below the threshold — the active account and every
        # candidate all in the 90s — "land somewhere healthy" has no answer,
        # and holding out for one costs the user the session. Sitting still
        # means burning the active account to 100% and taking a hard limit,
        # with the peer that resets in 8 minutes never tried. So in that state
        # the goal changes from "most headroom" to "soonest back": move to
        # whichever account recovers first and keep working through its reset.
        #
        # Deliberately narrow. It engages only when every measured OAuth
        # account is at/over the threshold, so a single healthy peer still
        # wins the normal way, and RECOVERY_HYSTERESIS_S below replaces the
        # percentage-point margin so two accounts in the 90s cannot ping-pong.
        # `policy` is decision headroom: equal to `headroom` when every gate
        # shares settings.threshold, and shifted by per-gate slack otherwise.
        # Threshold, landing, and the best-strategy hysteresis key on it.
        # Absolute `headroom` stays the unit of "really out of quota" (h <= 0,
        # the spent band, the recovery ratio).
        if policy is None:
            policy = headroom
        active_policy = policy.get(current)
        all_above = _every_account_above_threshold(
            oauth_candidates, policy, active_policy, settings.threshold
        )
        # "Is anything worth having?" — the most headroom any candidate with a
        # READABLE row offers. Two exclusions and no others:
        #
        # Unknown headrooms are skipped rather than counted as zero. A row we
        # cannot read is not evidence of an empty account — measured, one
        # sentinel row (expired token, locked keychain) made `all(...)` False
        # forever and parked the engine on the account resetting LAST.
        #
        # Nothing else is filtered, INCLUDING the no-return bar. An earlier
        # version of this comment claimed it was "scoped to choosable
        # candidates"; the code below has never done that and the two
        # paragraphs contradicted each other. Leaving the barred account in is
        # deliberate: this answers whether the FLEET has quota, and the bar is
        # about which account to move to, not about what exists. A peer just
        # above SPENT_HEADROOM_PCT can therefore turn the spent check off while
        # being unchoosable itself — the band is (SPENT_HEADROOM_PCT, active x
        # RATIO], up to 3 points wide at the defaults, and the one-way fallback
        # below is what stops that band parking the engine. A ratio floor used
        # to sit here too and inverted monotonicity; removing it is what let
        # the fallback do the job.
        best_candidate_headroom = max(
            (h for h in map(headroom.get, oauth_candidates) if h is not None),
            default=0.0,
        )
        active_recovery_ts = (
            _binding_recovery_ts(
                usage.get(current), self._models, now, self._windows,
                self._active_gates(),
            )
            if all_above
            else 0.0  # unread unless all_above; never a live sentinel
        )
        # consume-first, every account past the threshold, the active held back
        # by its WEEKLY window: whichever weekly-bound account resets first is
        # the perishable quota, however far out both resets are. See the
        # weekly-pair branch in the loop below.
        active_weekly = (
            consume_first
            and all_above
            and active_recovery_ts != float("inf")
            and _binding_is_weekly(
                usage.get(current), self._models, self._windows,
                self._active_gates(),
            )
        )

        qualifying: list[tuple[tuple, str]] = []
        fallback: list[tuple[tuple, str]] = []
        any_known = False
        for num in oauth_candidates:
            h = headroom.get(num)
            if h is None:
                continue
            # Same number as `h` when gates share one threshold.
            p = policy.get(num)
            if p is None:
                p = h
            any_known = True          # it EXISTS and is readable either way
            if h <= 0:
                continue  # itself at its limit — never a target
            reset_ts = (
                _seven_day_reset_ts(usage.get(num), now) if consume_first else None
            )
            recovery_ts = (
                _binding_recovery_ts(
                    usage.get(num), self._models, now, self._windows,
                    self._active_gates(),
                )
                if all_above
                else 0.0
            )
            # The weekly-pair axis (see the all-above block below). False
            # unless `active_weekly`, so outside consume-first with every
            # account past the threshold this is inert.
            weekly_pair = (
                active_weekly
                and recovery_ts != float("inf")
                and _reset_hour(recovery_ts) != _reset_hour(active_recovery_ts)
                and _binding_is_weekly(
                    usage.get(num), self._models, self._windows,
                    self._active_gates(),
                )
            )
            if num == no_return and not (
                weekly_pair
                and trigger in ("proactive", "consume-first")
                and recovery_ts < active_recovery_ts
            ):
                # The account we just left; see _no_return_account. Except a
                # weekly pair whose quota expires first: reset ORDER decides
                # that pair in both directions and does not move with burn, so
                # the leg back to the later reset can never qualify and the
                # bar has no flap to stop. Barred, the engine left a sooner
                # account at the threshold for a below-threshold peer, watched
                # the peer cross the threshold too, and then burned the
                # later-resetting peer while the sooner quota reset unused.
                continue
            if trigger in ("proactive", "consume-first"):
                # Landing must be healthy: an account at/over the threshold
                # would re-trigger on the very next tick. At-limit and failover
                # are escapes that skip this whole block — any account with real
                # headroom beats a blocked or dead one.
                if (100.0 - p) >= settings.threshold and not all_above:
                    continue
                if all_above:
                    # Checked before the strategies, because with nothing below
                    # the threshold, and accounts blocked on windows that return
                    # in minutes, both strategies want the same thing — the
                    # account that can work again first — so both take this
                    # gate and the matching key below. The one exception is the
                    # weekly-pair axis just below, where consume-first's own
                    # question (which weekly quota expires first) still has an
                    # answer. (Ordering matters: `if consume_first` catching
                    # first filtered on weekly ordering while the key sorted on
                    # binding recovery, two different axes, and left
                    # consume-first users with no anti-flap guard at all.)
                    #
                    # WHICH AXIS is decided per candidate, in one place — see
                    # _recovery_is_useful for the four holes that came from
                    # deciding it once, globally, from four scattered gates.
                    # Set and read under the same `all_above and trigger`
                    # condition, so it is always assigned before the key below.
                    # The weekly-pair axis. consume-first exists to spend the
                    # weekly quota that resets first, and that does not change
                    # because every account is past the threshold: with the
                    # active and this candidate both bound by their weekly
                    # windows, in different reset hours, the reset ORDER
                    # decides both directions. A later-resetting candidate is
                    # never a target, whatever its headroom; a sooner one is,
                    # once it holds at least SPENT_HEADROOM_PCT. The order is
                    # fixed rather than measured, so the leg back can never
                    # qualify and the pair cannot ping-pong; the active's own
                    # limit hands off through the at-limit trigger. Without
                    # this, both resets past RECOVERY_HORIZON_S put the pair on
                    # the headroom ratio, which held a 33h account until it was
                    # spent while a 4.5h peer's quota reset unused, and pulled
                    # the engine back off the sooner account whenever the later
                    # one had twice its headroom. `weekly_pair` is computed
                    # above the no-return bar, which reads it too.
                    if weekly_pair and recovery_ts > active_recovery_ts:
                        continue
                    if weekly_pair and h >= SPENT_HEADROOM_PCT:
                        by_recovery = True  # ranked on the soonest reset
                    else:
                        by_recovery = _recovery_is_useful(
                            recovery_ts,
                            active_recovery_ts,
                            active_headroom or 0.0,
                            best_candidate_headroom,
                            now,
                        )
                        if by_recovery:
                            # Hysteresis on the axis we actually rank by. It bounds
                            # the flap RATE rather than making a reverse move
                            # impossible: the target must come back meaningfully
                            # sooner than where we are.
                            if recovery_ts >= active_recovery_ts - RECOVERY_HYSTERESIS_S:
                                continue
                        else:
                            # Headroom axis, with a RATIO margin. Also a rate bound,
                            # not impossibility — headroom moves, so a target that
                            # burns down to a quarter of what it beat can qualify
                            # in reverse. That takes a 4x relative burn instead of
                            # the one point a strictly-greater test would need.
                            if h < (active_headroom or 0.0) * HORIZON_HEADROOM_RATIO:
                                if (
                                    (active_headroom or 0.0) <= SPENT_HEADROOM_PCT
                                    and h >= (active_headroom or 0.0)
                                    and recovery_ts
                                    < active_recovery_ts - RECOVERY_HYSTERESIS_S
                                ):
                                    fallback.append(((0, recovery_ts, -h), num))
                                continue
                elif consume_first:
                    # Purely proactive on reset ordering: below the threshold,
                    # only move to accounts whose weekly window resets sooner
                    # than the active one (above the threshold we must move, so
                    # any healthy account qualifies and the sort picks soonest).
                    if trigger == "consume-first" and (
                        reset_ts is None
                        or active_reset_ts is None
                        or _reset_hour(reset_ts) >= _reset_hour(active_reset_ts)
                    ):
                        continue
                elif active_policy is not None:
                    # best: the candidate must beat the active account by the
                    # full hysteresis margin (a one-way move like 99%→89%
                    # qualifies; near-line pairs can't flap back). On the
                    # policy scale that margin is slack-to-the-nearest-gate,
                    # which equals raw headroom when every gate shares one
                    # threshold.
                    if p - active_policy < settings.hysteresis_pct:
                        continue
            if all_above and trigger in ("proactive", "consume-first"):
                # Ranked on the axis its own gate decided, and TIERED so the two
                # stay comparable: a candidate returning inside the horizon
                # beats one that does not, whatever its headroom. Untiered, the
                # two key shapes were compared elementwise — a raw headroom
                # against an epoch timestamp — and headroom won on magnitude
                # alone. Falling through to the weekly key instead split the
                # filter and the sort across two axes, picking the candidate
                # with LESS headroom whenever its weekly reset was sooner.
                #
                # Scoped to the SAME triggers as the gate above: at-limit and
                # failover skip that gate deliberately, because there we are
                # escaping a dead account rather than optimising a return time.
                # `recovery_ts` in BOTH tiers. Tier 1 hard-coded 0.0 there,
                # which threw away a fact already in hand: two peers with equal
                # headroom past the horizon then tied, and the tie fell through
                # to sequence order. Measured — active 4 pts/300h, two peers
                # 8 pts each, one returning in 5h and one in 500h: base picks
                # the 5h account whichever slot it occupies, this branch picked
                # whichever came first in the list. Headroom still decides
                # first within the tier; the reset only breaks its ties, where
                # sooner is plainly better than lower slot number.
                key: tuple = (
                    (0, recovery_ts, -h) if by_recovery else (1, -h, recovery_ts)
                )
            elif consume_first:
                # Soonest weekly reset hour first (unknown resets sort last), most
                # slack before the next gate breaks ties, then sequence order.
                # `p` equals raw headroom when gates share one threshold.
                key = (
                    _reset_hour(reset_ts) if reset_ts is not None else float("inf"),
                    -p,
                )
            else:
                key = (-p,)
            qualifying.append((key, num))
        # Ascending by the strategy's key; list order (sequence order) breaks ties.
        qualifying = qualifying or fallback
        qualifying.sort(key=lambda t: t[0])
        return [num for _, num in qualifying], any_known, active_reset_ts

    # -- adaptive usage scheduling ---------------------------------------------

    def _collect_scheduled_usage(
        self,
        current: str,
        quarantined: set[str] = frozenset(),
        *,
        threshold: float | None = None,
    ) -> tuple[dict, dict[str, dict | str | None], dict[str, float | None]]:
        """Two-phase usage collection with an O(1) baseline.

        Phase A fetches the active account (when its persisted poll plan says
        it is due — poll_policy's urgent mode is what tightens that cadence
        near the band) plus ONE due candidate (the one with the stalest data
        — never-fetched first, then oldest fetch); everyone else is served
        from the usage store. Phase B refetches the active account and ALL
        candidates, less those parked at their limit, and recomputes
        before any switch decision when a switch could be near: active
        utilization within ``ESCALATION_MARGIN_PCT`` of the threshold, or
        active usage unknown (failover must not run on stale candidate data).
        At-limit, proactive, and ordinary unknown-usage failover selection
        never runs on the pre-escalation snapshot — those triggers imply the
        escalation condition (the deliberate exception: an owned-and-expired
        active is excluded above, so a post-idle-hold failover can run
        without escalating). The consume-first trigger can fire outside the
        escalation band, so it instead decides *provisionally* on the stored
        snapshot and, only when a switch would fire, re-runs an escalated
        collection and re-verifies the choice in ``_tick_inner`` (two-phase
        commit), plus a per-target ``UsageEntry.fresh`` gate (or a live hold
        from ``ccswap import-usage``, which stands in for freshness while it
        lasts) before performing.

        Stalest-first needs no rotation cursor: it reads the persisted store,
        so the loop and cron-driven ``--once`` runs schedule identically.
        Backoff (``backoffUntil``) is enforced by the collector even for the
        active account — a Retry-After must never be defeated — and during an
        idle-hold no candidate is polled at all (slow crawl for everything),
        until the hold passes its cap.
        Adapted cadences are persisted by the collector itself after each
        fetch (shared with every other surface), not by the engine.

        Returns ``(entries, usage, headroom)`` where ``usage`` carries
        decision values and ``headroom`` the derived headroom per account.
        """
        now = self.clock()
        # Quarantined accounts can never be switch targets, so spending the
        # single alternate poll slot (or an escalation fetch) on one is wasted.
        candidates = [
            n
            for n in self.switcher.switchable_account_numbers()
            if n != current and n not in quarantined
        ]

        pre = self.switcher.usage_entries_by_account(fetch=set())
        plan: set[str] = set()
        active_pre = pre.get(current)
        # The active account is nominated when never fetched, poll-due per its
        # persisted plan, or (no plan yet) past the normal cadence floor. The
        # collector's reserve() honors due-ness even inside the serve TTL, so
        # an urgent plan (60s while burning near the band) actually fetches.
        # A candidate-style plan (slower than any active plan can be) left
        # over from a role change the switcher never saw (e.g. a manual
        # login) is overridden past the active age cap. Exhausted accounts
        # carry their own bounded plan and become due normally.
        stale_candidate_plan = (
            active_pre is not None
            and active_pre.age_s is not None
            and active_pre.age_s >= poll_policy.ACTIVE_MAX_INTERVAL_S
            and (active_pre.poll_interval_s or 0.0)
            > poll_policy.ACTIVE_MAX_INTERVAL_S
            and (binding_pct(active_pre.fetched_last_good, self._models, self._windows) or 0.0)
            < 100.0  # the fetched reading: this decides cadence, not a switch
        )
        overslept_plan = (
            active_pre is not None
            and plan_oversleeps_interval(active_pre, now)
        )
        if (
            active_pre is None
            or active_pre.age_s is None
            or stale_candidate_plan
            or overslept_plan
            or (
                active_pre.next_poll_at is not None
                and now >= active_pre.next_poll_at
            )
            or (
                active_pre.next_poll_at is None
                and active_pre.age_s >= poll_policy.MIN_INTERVAL_S
            )
        ):
            plan.add(current)
        # No candidate is polled while an idle hold lasts. Past its cap the
        # engine counts toward a failover, and needs somewhere to go.
        if (
            self._idle_hold_since is None
            or now - self._idle_hold_since > IDLE_HOLD_MAX_S
        ):
            pick = due_candidate(candidates, pre, now)
            if pick is None:
                disabled = [
                    n
                    for n in self.switcher.disabled_account_numbers()
                    if n != current and n not in quarantined
                ]
                pick = due_candidate(disabled, pre, now)
            if pick is not None:
                plan.add(pick)
        self._check_stop()
        entries = self.switcher.usage_entries_by_account(
            fetch=plan,
            # A candidate-style plan on the active slot is deliberately
            # overridden after the active age cap; every other baseline
            # nomination preserves a valid future plan under the store lock.
            scheduled=not stale_candidate_plan,
        )
        usage = self._decision_usage(entries)

        active_value = usage.get(current)
        active_headroom = oauth.account_headroom(
            active_value if isinstance(active_value, dict) else None,
            self._models,
            self._windows,
        )
        # The caller's tick-snapshotted threshold, so one tick fetches and
        # decides on the same value even if apply_threshold() lands mid-tick.
        if threshold is None:
            threshold = self.settings.threshold
        gates = self._active_gates()
        if gates.overrides:
            policy_headroom = self._policy_headroom_value(
                active_value if isinstance(active_value, dict) else None, gates
            )
            near_threshold = (
                policy_headroom is not None
                and 100.0 - policy_headroom >= threshold - ESCALATION_MARGIN_PCT
            )
        else:
            near_threshold = (
                active_headroom is not None
                and 100.0 - active_headroom >= threshold - ESCALATION_MARGIN_PCT
            )
        # A blind active below its lines is waiting out its count, on a
        # reading that cannot move. The tick reads the landings itself once
        # it may leave (`_tick_inner`), so refreshing every peer on each
        # waiting tick would only spend their request budgets.
        if gates.overrides:
            policy_now = self._policy_headroom_value(
                active_value if isinstance(active_value, dict) else None, gates
            )
            at_line = policy_now is not None and 100.0 - policy_now >= threshold
        else:
            at_line = (
                active_headroom is not None
                and 100.0 - active_headroom >= threshold
            )
        waiting_blind = (
            _active_reading_blind(entries.get(current), now) and not at_line
        )
        escalate = bool(candidates) and not waiting_blind and (
            (active_headroom is None and active_value != USAGE_TOKEN_EXPIRED)
            or near_threshold
        )
        if escalate:
            escalation_fetch = {current, *candidates}
            # Escalation may beat ordinary candidate plans to obtain a fresh
            # switch decision, but a decision-trusted exhausted row short of
            # its reset cannot be a target. Preserve any plan at or beyond the
            # all-exhausted wake cadence (``plan_after_fetch`` plans an
            # exhausted row at that or wider) instead of refetching that token.
            # An active account running on extra-usage credits is still being
            # used: only a wider post-429 plan holds its reads.
            on_credits = _spend_has_room(active_value, allow_unlimited=True)
            for num in tuple(escalation_fetch):
                entry = entries.get(num)
                if (
                    num == current and on_credits and entry is not None
                    and (entry.poll_interval_s or 0.0)
                    <= poll_policy.EXHAUSTED_INTERVAL_S
                ):
                    continue
                if _parked_exhausted(
                    entry, usage.get(num), self._models, self._windows, now
                ):
                    escalation_fetch.remove(num)
            self._check_stop()
            entries = self.switcher.usage_entries_by_account(
                fetch=escalation_fetch
            )
            usage = self._decision_usage(entries)

        headroom = _headroom_by_account(usage, self._models, self._windows)
        return entries, usage, headroom

    def _perform(
        self,
        number: str,
        email: str,
        trigger: str,
        left: tuple[float | None, float],
    ) -> TickOutcome:
        if self.dry_run:
            current = self.switcher.current_account_number()
            current_email = self.switcher.account_email(current) if current else ""
            self._emit(
                SwitchEvent(
                    trigger=trigger,
                    from_ref=_ref(current, current_email) if current else None,
                    to_ref=_ref(number, email),
                    dry_run=True,
                )
            )
            return TickOutcome.SWITCHED

        # Hold the state lock across the whole recheck -> switch -> record
        # sequence so two concurrent engines (loop + cron --once) make one
        # serialized decision: the loser re-reads the winner's lastSwitchAt
        # and backs off instead of double-switching. No deadlock cycle: the
        # switch path (cswap FileLock + Claude Code locks) never takes the
        # state lock.
        with self._state_lock():
            state = self._read_state()
            if trigger in (
                "proactive", "consume-first", "home", "active-stale"
            ) and self._in_cooldown(state):
                self._emit(NoSwitchEvent(reason="cooldown"))
                return TickOutcome.NO_ACTION

            # Recheck `ccswap run` sessions under the state lock: one may have
            # registered, or a record become unreadable, since
            # `_freshen_target` looked outside the lock.
            if (
                self.switcher.account_kind_for(number) != "api_key"
                and (blocked := self._session_blocks_switch(number, email))
            ):
                self._emit(
                    NoSwitchEvent(reason=blocked, detail=f"account {number}")
                )
                return TickOutcome.NO_ACTION

            # Last check, under the state lock, so another engine cannot
            # switch between it and ours.
            self._check_stop()
            result = self.switcher.switch_to(number, json_output=True)
            if not result or not result.get("switched"):
                self._emit(
                    NoSwitchEvent(
                        reason="already-active",
                        detail=(result or {}).get("reason", ""),
                    )
                )
                return TickOutcome.NO_ACTION

            state["schemaVersion"] = STATE_SCHEMA_VERSION
            state["lastSwitchAt"] = self.clock()
            state["lastSwitchTo"] = number
            # WHERE we came from, so the next tick can refuse to undo this,
            # and WHAT IT LOOKED LIKE, so that refusal has a release that burn
            # cannot fake. See `_left_account_recovered` for why the present
            # state alone cannot supply one. `inf` is stored as null: it is not
            # portable JSON, and every other reader of this file would have to
            # learn about it.
            state["lastSwitchFrom"] = (result.get("from") or {}).get("number")
            state["leftHeadroom"], recovery = left
            state["leftRecoveryAt"] = None if recovery == float("inf") else recovery
            # A `consume-first` phase-2 refetch can write the SAME (None,
            # None) shape a `failover` departure writes, whenever the
            # refetched active row has a `pct` but is otherwise unmeasurable
            # in the same tick its weekly reset is known --
            # `account_headroom` needs a numeric `pct`, `_seven_day_reset_ts`
            # needs only `resets_at`. Inferring the trigger from the two
            # nulls then runs the wrong legs. Record it directly so the
            # reader never has to guess.
            state["leftTrigger"] = trigger
            if trigger == "credit-fallback":
                state["creditFallbackParked"] = number
                state["creditFallbackParkedSwitch"] = self._last_switch_stamp()
            else:
                state.pop("creditFallbackParked", None)
                state.pop("creditFallbackParkedSwitch", None)
            atomic_write_json(self.state_path, state)

        self._emit(
            SwitchEvent(
                trigger=trigger,
                from_ref=result.get("from"),
                to_ref=result.get("to"),
                warnings=result.get("warnings", []),
            )
        )
        return TickOutcome.SWITCHED

    # -- helpers --------------------------------------------------------------

    def _decision_usage(self, entries: Mapping[str, UsageEntry]) -> dict:
        """Each account's decision value, with ``autoswitch.weeklyCaps``
        applied: a capped account's 7d window reads 100% at its cap, so every
        gate leaves it before the cap and none lands on it past it."""
        caps = weekly_cap_map(self._decision_caps)
        return {
            num: weekly_capped(entry.decision_value(), caps.get(str(num)))
            for num, entry in entries.items()
        }

    def _uncapped_spent(self, entry: UsageEntry | None) -> bool:
        """At its real limit, not only at a ``weeklyCaps`` cap."""
        value = entry.decision_value() if entry is not None else None
        h = oauth.account_headroom(
            value if isinstance(value, dict) else None, self._models, self._windows
        )
        return h is not None and h <= 0

    def _last_switch_stamp(self) -> str | None:
        """sequence.json's ``lastSwitchAt``: every ccswap switch, by hand or not, moves it."""
        return (self.switcher._get_sequence_data() or {}).get("lastSwitchAt")

    def _in_cooldown(self, state: dict, *, now: float | None = None) -> bool:
        if now is None:
            now = self.clock()
        # Every completed switch records its timestamp in sequence.json.
        # Metadata writes preserve it, including across restarts / auto --once.
        # Either that record or the engine's own deadline can hold the cooldown.
        sequence = self.switcher._get_sequence_data() or {}
        switched_at = _parse_reset_ts(sequence.get("lastSwitchAt"))
        if switched_at is not None:
            elapsed = now - switched_at
            if 0 <= elapsed < self.settings.cooldown_seconds:
                return True
        last = state.get("lastSwitchAt")
        if not isinstance(last, (int, float)):
            return False
        return (now - last) < self.settings.cooldown_seconds

    def _check_model_names(
        self, quarantined: set[str], usage: dict[str, dict | str | None]
    ) -> None:
        """One-shot ``autoswitch.model`` typo guard.

        A configured name that no account reports means the filter looks
        active while gating nothing. That's only provable once every
        relevant oauth account has readable usage this tick — adaptive
        polling legitimately leaves gaps before that — and never worth a
        forced refresh of its own.
        """
        wanted = {m.lower(): m for m in self._models if m.lower() != "all"}
        if not wanted:
            self._model_check_done = True  # bare "all" needs no name match
            return
        relevant = [
            n
            for n in self.switcher.switchable_account_numbers()
            if n not in quarantined
            and self.switcher.account_kind_for(n) != "api_key"
        ]
        values = [usage.get(n) for n in relevant]
        readable = [v for v in values if isinstance(v, dict)]
        if not readable or len(readable) != len(values):
            return  # not every account observed yet — re-check next tick
        seen = {
            s["name"].lower()
            for v in readable
            for s in (v.get("scoped") or [])
            if isinstance(s, dict) and isinstance(s.get("name"), str)
        }
        self._model_check_done = True
        missing = [name for low, name in wanted.items() if low not in seen]
        if missing:
            self._emit(
                ConfigWarningEvent(
                    message=(
                        f"{', '.join(missing)} matches no account's per-model "
                        "window — that gate is not being watched (typo in "
                        "autoswitch.model or autoswitch.modelThresholds?)"
                    )
                )
            )

    def _earliest_recovery(
        self, usage: dict[str, dict | str | None]
    ) -> datetime | None:
        """Earliest moment any account becomes usable again (UTC), or None
        when that moment can't be proven.

        Per account that's the *latest* reset among its ≥100% relevant
        windows — an account blocked on both 5h and a scoped weekly limit
        isn't usable when the 5h rolls over — then the minimum across
        accounts, the active one included (its recovery also ends the
        blocked state). A blocked account whose exhausted windows carry no
        reset time at all could recover at any moment, so it makes the whole
        answer unprovable: return None and let the bounded blocked-cadence
        fallback re-check, rather than sleeping toward another account's
        later known reset."""
        earliest: float | None = None
        now = self.clock()
        for value in usage.values():
            if not isinstance(value, dict):
                continue
            blocked = [
                resets_at
                for _, pct, resets_at in oauth.relevant_windows(
                    value, self._models, self._windows
                )
                if pct >= 100.0
            ]
            if not blocked:
                continue  # not exhausted — doesn't gate the blocked state
            usable_at = _limiting_reset_ts(value, self._models, self._windows)
            if usable_at is None or usable_at <= now:
                return None  # blocked with unprovable recovery — don't oversleep
            if earliest is None or usable_at < earliest:
                earliest = usable_at
        if earliest is None:
            return None
        return datetime.fromtimestamp(earliest, tz=timezone.utc)

    def _emit(self, event: AutoSwitchEvent) -> None:
        _deliver(self, event)
        if self._notifier is not None:
            self._notifier.handle(event)

    # -- loop -------------------------------------------------------------------

    def stop(self) -> None:
        """Ask ``run_loop`` to exit; wakes it from any sleep. Safe to call
        before the loop starts — the stop is never cleared, so the loop
        exits immediately (engines are single-use). A tick in progress gives up
        at its next step; a switch already begun is completed."""
        self._stop.set()
        self._wake.set()

    def wake(self) -> None:
        """Cut the current inter-tick sleep short and tick now."""
        self._wake.set()

    def _pin_poll_inputs(self) -> None:
        gates = gate_thresholds(self.settings)
        self.switcher.set_poll_policy_inputs(
            self.settings.threshold,
            effective_model_names(self.settings),
            self._windows,
            gate_thresholds=gates.overrides or None,
            weekly_caps=self.settings.weekly_caps,
        )

    def _active_gates(self) -> GateThresholds:
        """Gates for the tick in progress, else the live settings.

        ``_tick_inner`` snapshots these from the settings object it captured,
        so a TUI ``apply_threshold`` mid-fetch cannot move the decision and
        the escalation check onto different numbers.
        """
        gates = getattr(self, "_decision_gates", None)
        if gates is not None:
            return gates
        settings = getattr(self, "settings", None)
        if isinstance(settings, AutoSwitchSettings):
            return gate_thresholds(settings)
        # Direct unit calls build a bare stand-in with only ``_models``.
        return gate_thresholds(AutoSwitchSettings())

    def _policy_headroom_value(
        self,
        usage: dict | str | None,
        gates: GateThresholds | None = None,
    ) -> float | None:
        """Headroom on the shared-threshold scale.

        With no per-gate overrides this is ``account_headroom`` itself, so
        every comparison that already keys on ``100 - headroom`` vs
        ``settings.threshold`` is unchanged. With overrides it is
        ``(100 - threshold) + slack``, where slack is the distance to the
        nearest gate: it drops to ``100 - threshold`` exactly when any gate
        trips, and differences of it are differences of slack (the hysteresis
        unit).
        """
        gates = self._active_gates() if gates is None else gates
        raw = usage if isinstance(usage, dict) else None
        if not gates.overrides:
            return oauth.account_headroom(raw, self._models, self._windows)
        windows = oauth.relevant_windows(raw, self._models, self._windows)
        if not windows:
            return None
        label, pct, _resets_at = min(
            windows,
            key=lambda w: (gates.for_label(w[0]) - w[1], -w[1]),
        )
        shift = gates.default - gates.for_label(label)
        return (100.0 - pct) - shift

    def _policy_headroom_map(
        self,
        usage: dict[str, dict | str | None],
        headroom: dict[str, float | None],
    ) -> dict[str, float | None]:
        """Per-account decision headroom. The absolute map when every gate
        shares ``threshold`` (same object, so ranking cannot drift)."""
        if not self._active_gates().overrides:
            return headroom
        return {
            num: self._policy_headroom_value(value if isinstance(value, dict) else None)
            for num, value in usage.items()
        }

    def _binding_gate(
        self, usage_value, absolute_headroom: float | None
    ) -> tuple[str, float | None, float]:
        """``(window, used, gate)`` of the gate nearest to (or past) its
        line: ``("", used, threshold)`` when gates share one threshold,
        otherwise the tightest window, ``("Fable", 35.0, 40.0)``."""
        gates = self._active_gates()
        used = None if absolute_headroom is None else 100.0 - absolute_headroom
        if not gates.overrides:
            return "", used, gates.default
        windows = oauth.relevant_windows(
            usage_value if isinstance(usage_value, dict) else None,
            self._models,
            self._windows,
        )
        if not windows:
            return "", used, gates.default
        label, pct, _resets_at = min(
            windows,
            key=lambda w: (gates.for_label(w[0]) - w[1], -w[1]),
        )
        return label, pct, gates.for_label(label)

    def _below_threshold_event(self, usage_value, absolute_headroom: float) -> NoSwitchEvent:
        """``"50% < 90%"`` when gates share one threshold (the historical
        text); otherwise the tightest gate, ``"Fable 35% < 40%"``."""
        label, used, gate = self._binding_gate(usage_value, absolute_headroom)
        return NoSwitchEvent.below_threshold(label, used, gate)

    def _emit_switch_blocked(
        self,
        trigger: str,
        reason: str,
        active_ref: dict,
        usage_value,
        absolute_headroom: float | None,
        candidates: list[str],
    ) -> None:
        """Alert that the active account is over its line with nowhere to go.

        Only for a tick that set out to leave because a gate tripped
        (``proactive``/``at-limit``): a below-threshold consume-first nudge
        or a failover has nothing spent to warn about.
        """
        if trigger not in ("proactive", "at-limit"):
            return
        label, used, gate = self._binding_gate(usage_value, absolute_headroom)
        self._emit(
            SwitchBlockedEvent(
                active=active_ref,
                used_pct=used,
                gate=label,
                gate_pct=gate,
                reason=reason,
                candidates=candidates,
            )
        )

    def _clears_gates(
        self,
        usage_value,
        absolute_headroom: float | None,
        threshold: float | None = None,
    ) -> bool:
        """Would ranking accept this account as a healthy landing spot?

        The complement of "any gate has tripped". With no overrides this is
        ``headroom > 100 - threshold``, the check the recovery release
        already used. ``threshold`` is the tick's snapshotted shared threshold;
        it matches ``_active_gates().default``.
        """
        if absolute_headroom is None:
            return False
        gates = self._active_gates()
        limit = gates.default if threshold is None else threshold
        if not gates.overrides:
            return absolute_headroom > 100.0 - limit
        policy = self._policy_headroom_value(usage_value)
        return policy is not None and policy > 100.0 - limit

    def apply_threshold(self, threshold: float) -> None:
        """Session override from the TUI: retarget the trigger and poll
        cadence mid-run. Gates that inherit ``threshold``
        follow it; an explicit 5h/7d/model threshold does not. The
        frozen-settings swap is atomic and each tick snapshots
        ``self.settings`` once, so no locking."""
        self.settings = replace(self.settings, threshold=threshold)
        self._pin_poll_inputs()

    def apply_gates(self, settings: AutoSwitchSettings) -> None:
        """TUI gate edit (5h, weekly, per-model). Poll cadence follows now;
        decisions, including a newly gated model's window, from the next
        tick."""
        self.settings = settings
        self._pin_poll_inputs()

    def _next_delay(self, outcome: TickOutcome) -> float:
        interval = self.settings.interval_seconds
        if outcome is TickOutcome.BLOCKED:
            if self._sleep_until_ts is not None:
                delay = self._sleep_until_ts - self.clock()
                return min(max(delay, interval), MAX_SLEEP_S)
            if self._blocked_wait_long:
                # Truly exhausted with no reset time known / no candidates.
                return max(interval, NO_RESET_FALLBACK_S)
            # Blocked on something that can resolve any tick (hysteresis,
            # unreadable usage) — keep the normal cadence so the at-limit
            # escape isn't missed.
        elif outcome is TickOutcome.NO_ACTION and self._idle_hold_slow:
            # Idle-hold: Claude is idle on an expired token — nothing changes
            # until the user comes back, so crawl. Worst case protection
            # resumes one slow tick after they do.
            return max(interval, NO_RESET_FALLBACK_S)
        # ±10% jitter so multiple machines don't synchronize their API hits.
        return self._respect_poll_plan(interval * (0.9 + 0.2 * random.random()))

    def _respect_poll_plan(self, delay: float) -> float:
        """Shorten a normal-cadence sleep to the store's own next-poll time.

        The planner tightens the active row to URGENT_INTERVAL_S while it
        burns toward the threshold, but the loop always slept
        ``interval_seconds`` — so the plan ran late. Measured mid-episode: the
        row was due 112s ago while the engine still had minutes of sleep left.

        Only ever shortens, never below the planner's floor: the 429 budget
        lives in the plan, and this makes the loop obey it rather than
        override it. Best-effort — the unshortened delay is always safe.
        """
        try:
            current = self.switcher.current_account_number()
            if current is None:
                return delay
            entry = self.switcher.usage_entries_by_account(fetch=set()).get(current)
            if entry is None or entry.next_poll_at is None:
                return delay
            due_in = entry.next_poll_at - self.clock()
            # Clamp the DEADLINE, not the result. max(min(delay, due_in), U)
            # raises a delay that was ALREADY below U: at the configurable
            # floor of 15s it turns a 13.5s jittered sleep into 60s, and at
            # the 60s default it flattens the entire lower jitter half.
            # Bounding due_in instead keeps "only ever shortens" true at every
            # configured interval, and still refuses to poll faster than the
            # planner's own floor when the row is overdue.
            return min(delay, max(due_in, poll_policy.URGENT_INTERVAL_S))
        except Exception:
            return delay

    def run_loop(self) -> int:
        """Tick forever (until :meth:`stop`); a failing tick never kills it."""
        self.claim()
        try:
            return self._run_loop()
        finally:
            if self._engine_lock is not None:
                self._engine_lock.release()
                self._engine_lock = None

    _engine_lock: FileLock | None = None
    _consumer_gone = False  # set by `_deliver`

    def claim(self) -> None:
        """Take the provider's engine lock now (:func:`hold_engine_lock`), so a
        host can refuse before announcing a start; ``run_loop`` keeps it."""
        if self._engine_lock is None:
            self._engine_lock = hold_engine_lock(self.switcher.backup_dir, "claude", self.dry_run)

    def _run_loop(self) -> int:
        # Once per loop, not per tick: a settings key nothing reads would
        # otherwise leave the loop running on a default with no trace of why.
        log_unrecognized_keys(self.switcher.backup_dir)
        while True:
            # Clear at the top, not after the wait: a wake() racing a wait
            # timeout is then never lost — the tick right after this clear
            # already sees whatever settings that wake announced.
            self._wake.clear()
            if self._stop.is_set() or self._consumer_gone:
                return 0
            try:
                outcome = self.tick()
            except Exception as e:  # pragma: no cover - tick() already guards
                self._emit(
                    ErrorEvent(message=f"{type(e).__name__}: {e}", transient=True)
                )
                outcome = TickOutcome.ERROR
            delay = self._next_delay(outcome)
            if self._ahead_wake_at is not None:
                # Land a tick inside the refresh-ahead window even when the
                # interval or a long blocked sleep would step over it.
                delay = min(delay, max(self._ahead_wake_at - self.clock(), 1.0))
            if delay > self.settings.interval_seconds * 1.5:
                until = datetime.now(timezone.utc) + timedelta(seconds=delay)
                self._emit(
                    SleepEvent(
                        seconds=delay,
                        until=until.isoformat(timespec="seconds").replace(
                            "+00:00", "Z"
                        ),
                    )
                )
            self._wake.wait(delay)
