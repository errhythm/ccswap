"""Use plan: one label per account for `ccswap list`.

Turns "burn the account whose weekly limit resets soonest, switch only to one
with headroom in both windows" into a state per account. Pure: it reads the
5h and 7d windows of readings it is handed and never fetches anything. It does
not drive auto-switching, which decides on its own (``_select_consume_first_switchable``).
"""

from __future__ import annotations

from typing import NamedTuple

from ccswap import oauth, pace
from ccswap.poll_policy import parse_reset_ts

# Least share of the week worth calling "unused" at reset; below it is noise.
UNUSED_MIN_PCT = 10.0


class UsePlanInput(NamedTuple):
    usage: dict | None  # the reading to judge; None when none is fresh enough
    fetched_at: float | None
    disabled: bool = False
    standby: bool = False


def _window(usage: dict, key: str, now: float) -> dict | None:
    """The window when it still describes a running window with a known pct."""
    w = usage.get(key)
    if not isinstance(w, dict) or not isinstance(w.get("pct"), (int, float)):
        return None
    return None if oauth.window_reset_passed(w, now) else w


def use_plans(readings: dict[str, UsePlanInput], now: float) -> dict[str, dict]:
    """``{account: {"state", "until", "unused_pct"}}``; an absent account has no label.

    States: ``blocked`` (7d full, until its reset), ``waiting`` (5h full, until
    its reset), ``use-now`` (headroom and the soonest weekly reset), ``unused``
    (headroom, but on pace ``unused_pct`` of the week is lost at reset) and
    ``later``.
    """
    plans: dict[str, dict] = {}
    headroom: dict[str, tuple[float, float | None, dict | None]] = {}  # (headroom, weekly reset, 7d window)
    for num, r in readings.items():
        if r.disabled or not isinstance(r.usage, dict):
            continue
        five, seven = _window(r.usage, "five_hour", now), _window(r.usage, "seven_day", now)
        if seven and seven["pct"] >= 100:
            plans[num] = {"state": "blocked", "until": parse_reset_ts(seven.get("resets_at")), "unused_pct": None}
        elif five and five["pct"] >= 100:
            plans[num] = {"state": "waiting", "until": parse_reset_ts(five.get("resets_at")), "unused_pct": None}
        else:
            room = oauth.account_headroom({**r.usage, "five_hour": five, "seven_day": seven}, ())
            if room is not None and room > 0:
                reset = parse_reset_ts(seven.get("resets_at")) if seven else None
                headroom[num] = (room, reset if reset is not None and reset > now else None, seven)

    eligible = [n for n in headroom if not readings[n].standby]
    ranked = [(headroom[n][1], n) for n in eligible if headroom[n][1] is not None]
    # min() keeps the first minimal element, so ties go to the earliest slot.
    if ranked:
        winner = min(ranked, key=lambda t: t[0])[1]
    elif eligible:
        winner = max(eligible, key=lambda n: headroom[n][0])
    else:
        winner = None
    if winner is not None:
        plans[winner] = {"state": "use-now", "until": None, "unused_pct": None}

    for num, (_room, reset, seven) in headroom.items():
        if num == winner:
            continue
        r = readings[num]
        result = pace.compute_pace(seven, fetched_at=r.fetched_at)
        total = pace.projected_total_pct(result) if result else None
        unused = None if total is None else max(0.0, 100.0 - total)
        if unused is not None and unused >= UNUSED_MIN_PCT:
            plans[num] = {"state": "unused", "until": reset, "unused_pct": unused}
        else:
            plans[num] = {"state": "later", "until": None, "unused_pct": None}
    return plans
