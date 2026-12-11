"""``ccswap codex check``: may a Codex launch start without spending credits?

Every Codex launcher (the ``codex`` PATH shim, nightcore, plugins) asks this
before it starts work. Once the plan's 5-hour or weekly quota is used up,
Codex silently draws paid credits, so the gate refuses a little before that:
at :data:`STOP_PCT` on either window.

Exit codes follow sysexits so a shell caller can tell them apart:

* 0 (``EXIT_ALLOW``): quota left, go ahead.
* 75 (``EXIT_REFUSE``, EX_TEMPFAIL): quota is used up; the next launch would
  spend credits. Retry after the window resets.
* 69 (``EX_UNAVAILABLE``): no trustworthy reading, so the gate fails closed.

``--override`` never changes the decision. A caller that the user explicitly
told to spend credits records that with it, which logs the use and notifies.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar

from ccswap.autoswitch import AutoSwitchEvent, QuotaDisplay
from ccswap.usage_store import SERVE_TTL_S, STALE_OK_S

EXIT_ALLOW = 0
EXIT_REFUSE = 75
EXIT_UNAVAILABLE = 69

# Refuse at this used percent: the last 2% covers work already in flight and
# the reading's age, so a launch never starts on credits.
STOP_PCT = 98.0

OVERRIDE_LOG = "credit-overrides.log"


@dataclass(frozen=True)
class CodexCreditOverrideEvent(AutoSwitchEvent):
    """Someone launched Codex past the credit guard on purpose."""

    kind: ClassVar[str] = "codex-credit-override"
    account: dict | None  # account_ref shape
    reason: str

    def _fields(self) -> dict:
        return {"account": self.account, "reason": self.reason}

    def human(self, mode: QuotaDisplay = QuotaDisplay()) -> str:
        who = "" if self.account is None else (
            f"Account-{self.account.get('number')} ({self.account.get('email')}): "
        )
        return f"{who}Codex launched past the credit guard, so it may spend credits ({self.reason})"


@dataclass(frozen=True)
class GateDecision:
    code: int
    reason: str
    account: dict | None = None
    weekly_used: float | None = None
    five_hour_used: float | None = None
    credits_balance: float | None = None
    reading_age: float | None = None

    @property
    def allowed(self) -> bool:
        return self.code == EXIT_ALLOW

    def to_json(self) -> dict:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "account": self.account,
            "weeklyUsed": self.weekly_used,
            "fiveHourUsed": self.five_hour_used,
            "creditsBalance": self.credits_balance,
            "readingAge": self.reading_age,
        }


def _pct(usage: dict, key: str) -> float | None:
    window = usage.get(key)
    pct = window.get("pct") if isinstance(window, dict) else None
    if isinstance(pct, bool) or not isinstance(pct, (int, float)):
        return None
    return float(pct)


def _number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def decide(usage: dict | None, *, account: dict | None = None,
           age: float | None = None) -> GateDecision:
    """The gate's verdict on one account's usage reading."""
    usage = usage if isinstance(usage, dict) else {}
    weekly = _pct(usage, "weekly")
    five_hour = _pct(usage, "five_hour")
    credits = usage.get("credits") if isinstance(usage.get("credits"), dict) else {}
    allowance = (usage.get("credit_allowance")
                 if isinstance(usage.get("credit_allowance"), dict) else {})
    balance = _number(credits.get("balance"))
    found = dict(account=account, weekly_used=weekly, five_hour_used=five_hour,
                 credits_balance=balance, reading_age=age)

    if weekly is None and five_hour is None:
        return GateDecision(EXIT_UNAVAILABLE, "no Codex quota reading", **found)
    for label, pct in (("weekly", weekly), ("5-hour", five_hour)):
        if pct is not None and pct >= STOP_PCT:
            return GateDecision(
                EXIT_REFUSE,
                f"Codex {label} quota is {pct:.0f}% used; more work would spend credits",
                **found,
            )
    remaining = _number(allowance.get("remaining"))
    exhausted = allowance.get("limit_reached") is True or (remaining is not None and remaining <= 0)
    has_credits = (credits.get("has_credits") is True or credits.get("unlimited") is True
                   or (balance is not None and balance > 0))
    if exhausted and has_credits:
        return GateDecision(
            EXIT_REFUSE,
            "Codex plan allowance is used up; more work would spend credits",
            **found,
        )
    return GateDecision(EXIT_ALLOW, "Codex quota left", **found)


def trust_window(settings) -> float:
    """How old a reading may be and still decide: ``ccswap auto`` refreshes
    it every ``autoswitch.intervalSeconds``, and a fetch is served for
    ``SERVE_TTL_S``; a minute more absorbs a slow tick. Never longer than
    ``STALE_OK_S``, the age the switch engine itself stops trusting: a
    long auto interval must not let a 2% margin ride on an hour-old reading."""
    return min(float(settings.interval_seconds) + SERVE_TTL_S + 60.0, STALE_OK_S)


def check(switcher, settings, *, now: float | None = None) -> GateDecision:
    """Decide for the active Codex account, fetching once if the stored
    reading is too old to trust."""
    from ccswap.codex_usage_store import read_usage

    now = time.time() if now is None else now
    try:
        accounts = switcher.managed_accounts()
        active = switcher.current_account_number()
    except Exception as exc:  # an unreadable store fails closed
        return GateDecision(EXIT_UNAVAILABLE, f"cannot read Codex accounts: {exc}")
    if not accounts:
        return GateDecision(
            EXIT_UNAVAILABLE, "no Codex account is managed; run 'ccswap codex add'"
        )
    if active is None or active not in accounts:
        return GateDecision(
            EXIT_UNAVAILABLE,
            "the active Codex login is not a managed account; run 'ccswap codex add'",
        )
    account = accounts[active]
    ref = {"number": int(active), "email": account.get("email")}
    window = trust_window(settings)

    entry = read_usage(switcher.provider_dir, active, account, now)
    if entry.last_good is None or entry.age_s is None or entry.age_s > window:
        try:
            snapshot = switcher.accounts_snapshot(fetch={active})
            entry = next(a.usage for a in snapshot.accounts if str(a.number) == active)
        except Exception as exc:  # no reading, so fail closed
            return GateDecision(
                EXIT_UNAVAILABLE, f"cannot read Codex usage: {exc}", account=ref
            )
        if entry.last_good is None or entry.age_s is None or entry.age_s > window:
            detail = f": {entry.last_error}" if entry.last_error else ""
            return GateDecision(
                EXIT_UNAVAILABLE, f"no fresh Codex usage reading{detail}", account=ref,
                reading_age=entry.age_s,
            )
    # The reading belongs to the login that was active when the check began.
    # If a switch landed meanwhile, that verdict would be about the wrong
    # account, so fail closed and let the caller retry.
    try:
        unchanged = (switcher.current_account_number() == active
                     and switcher.managed_accounts().get(active) == account)
    except Exception:
        unchanged = False
    if not unchanged:
        return GateDecision(
            EXIT_UNAVAILABLE, "the active Codex login changed during the check; retry",
            account=ref,
        )
    return decide(entry.last_good, account=ref, age=round(entry.age_s, 1))


def record_override(switcher, decision: GateDecision, *, now: float | None = None) -> None:
    """Log and announce a launch past a refusal (75) or an unknown (69).
    Never raises: the user asked for the launch, and a full disk must not
    block it."""
    from ccswap.notify import EventNotifier

    now = time.time() if now is None else now
    line = json.dumps({
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        **decision.to_json(),
    })
    try:
        path = Path(switcher.provider_dir) / OVERRIDE_LOG
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as log:
            log.write(line + "\n")
    except OSError:
        pass
    notifier = EventNotifier.for_engine(switcher.backup_dir, "codex", False)
    if notifier is not None:
        notifier.handle(CodexCreditOverrideEvent(account=decision.account, reason=decision.reason))
