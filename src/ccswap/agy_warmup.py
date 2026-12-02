"""Opt-in Antigravity five-hour window warming (``autoswitch.antigravityWarmup``).

One ``Reply OK.`` prompt runs as an idle inactive saved account through the
same private-HOME custody path as ``/usage``, so token rotation, conflicts and
crashes follow the existing recovery flow. A guard is written under the agy
lock before the child starts: an ambiguous outcome must never cause a retry.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from typing import TYPE_CHECKING

from ccswap.agy import _USAGE_TIMEOUT
from ccswap.agy_autoswitch import MAX_USAGE_AGE_S, gemini_windows
from ccswap.poll_policy import parse_reset_ts
from ccswap.settings import atomic_write_json
from ccswap.warmup import WINDOW_S, _read_claims

if TYPE_CHECKING:
    from ccswap.agy import AgyAccountSwitcher
    from ccswap.models import AccountSnapshot

PROMPT = "Reply OK."
STATE_FILENAME = "agy-warmup.json"


def _ready(usage: dict | None, fetched_at: object, now: float) -> bool:
    """A fresh Gemini reading with weekly room and an idle five-hour window."""
    if (isinstance(fetched_at, bool) or not isinstance(fetched_at, (int, float))
            or not 0 <= now - fetched_at <= MAX_USAGE_AGE_S):
        return False
    windows = {label: (pct, resets_at) for label, pct, resets_at in gemini_windows(usage, now)}
    if "Weekly" not in windows or "5h" not in windows or windows["Weekly"][0] >= 100:
        return False
    reset = parse_reset_ts(windows["5h"][1])
    # Even a 0% window may be running; only a reading taken after its reset proves it idle.
    return reset is not None and reset <= fetched_at


def eligible(account: AccountSnapshot, now: float) -> bool:
    entry = account.usage
    return (not account.is_active and account.switchable and entry.recovery is None
            and entry.sentinel is None and entry.last_error is None
            and _ready(entry.last_good, entry.fetched_at, now))


def _key(email: str) -> str:
    return hashlib.sha256(email.encode()).hexdigest()


def tick(switcher: AgyAccountSwitcher, clock: Callable[[], float],
         report: Callable[[str], None], enabled: Callable[[], bool], *,
         dry_run: bool = False) -> None:
    """Warm at most one eligible account per pass, from cached readings only."""
    path = switcher.backup_dir / STATE_FILENAME
    snapshot = switcher.accounts_snapshot(fetch=set())
    for account in snapshot.accounts:
        if not enabled():
            return
        if not eligible(account, clock()):
            continue
        key = _key(account.email)
        if dry_run:
            if _read_claims(path).get(key, 0) > clock():
                continue
            report(f"Account-{account.number}: would warm five-hour window")
            return

        def claim(cached: dict) -> bool:
            now = clock()
            claims = _read_claims(path)
            if (claims.get(key, 0) > now or not enabled() or cached.get("error") is not None
                    or not _ready(cached.get("lastGood"), cached.get("fetchedAt"), now)):
                return False
            claims = {k: v for k, v in claims.items() if v > now}
            claims[key] = now + WINDOW_S + _USAGE_TIMEOUT
            atomic_write_json(path, claims)
            return True

        try:
            if not switcher.warm_up(account.number, account.email, PROMPT, claim):
                continue
            report(f"Account-{account.number}: warmup request completed")
        except Exception:
            # Neither exception text nor child output is safe to log.
            report(f"Account-{account.number}: warmup skipped or failed")
        return
