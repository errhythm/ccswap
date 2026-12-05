"""Use plan: one label per account for `ccswap list`.

Turns "burn the account whose weekly limit resets soonest, switch only to one
with headroom in both windows" into a state per account. Pure: it reads the
5h and 7d windows of readings it is handed and never fetches anything. It does
not drive auto-switching, which decides on its own (``_select_consume_first_switchable``).
"""

from __future__ import annotations

from typing import NamedTuple

from ccswap import oauth, pace
from ccswap.poll_policy import parse_reset_ts, weekly_capped
from ccswap.settings import GateThresholds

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


def _slot_key(num: str) -> tuple[int, str]:
    return (len(num), num)  # numeric order for digit strings


def _running(usage: dict, now: float) -> dict:
    """``usage`` without windows whose reset has passed: their pct describes
    a window that ended."""
    out = {k: v for k, v in usage.items()
           if not (k in ("five_hour", "seven_day") and oauth.window_reset_passed(v, now))}
    scoped = usage.get("scoped")
    if isinstance(scoped, list):
        out["scoped"] = [w for w in scoped if isinstance(w, dict) and not oauth.window_reset_passed(w, now)]
    return out


def use_plans(
    readings: dict[str, UsePlanInput],
    now: float,
    gates: GateThresholds | None = None,
    active: str | None = None,
    models: tuple[str, ...] = (),
    caps: dict[str, float] | None = None,
    windows: tuple[str, ...] = ("5h", "7d"),
) -> dict[str, dict]:
    """``{account: {"state", "until", "unused_pct", "why"}}``; an absent account
    has no label.

    States: ``blocked`` (7d or a watched model window full, until its reset),
    ``waiting`` (5h at its auto-switch threshold or a refused probe, until the
    later of the two lifts), ``use-now`` (every watched window under its
    threshold and the soonest weekly reset, else the most headroom),
    ``unused`` (on pace ``unused_pct`` of the week is lost at reset) and
    ``later``. ``gates``, ``models``, ``caps`` (slot -> weekly cap pct) and
    ``windows`` are auto-switch's, so "use now" never names an account auto
    would leave; without gates only 100% counts as full. Ties go to
    ``active``, then the lowest slot, whatever order ``readings`` has.
    """
    def line(label: str) -> float:
        return gates.for_label(label) if gates is not None else 100.0

    plans: dict[str, dict] = {}
    headroom: dict[str, tuple[float, float | None, dict | None, bool]] = {}
    for num, r in readings.items():
        if r.disabled or not isinstance(r.usage, dict):
            continue
        usage = _running(weekly_capped(r.usage, (caps or {}).get(num)), now)
        five, seven = _window(usage, "five_hour", now), _window(usage, "seven_day", now)
        watched = oauth.relevant_windows(usage, models, windows)
        full = [(label, at) for label, pct, at in watched
                if label not in ("5h", "rejected") and pct >= 100]
        if seven and seven["pct"] >= 100:
            full.insert(0, ("7d", seven.get("resets_at")))
        waits = [(parse_reset_ts(five.get("resets_at")), f"5h at {five['pct']:.0f}%")] \
            if five and five["pct"] >= line("5h") else []
        rejected = usage.get("rejected")
        if isinstance(rejected, dict):
            lifts = parse_reset_ts(rejected.get("resets_at"))
            if lifts is None or lifts > now:
                waits.append((lifts, "limit reached"))
        if full:
            label, at = full[0]
            plans[num] = _plan("blocked", parse_reset_ts(at), why=label)
        elif waits:
            # Usable only once every wait has lifted: the latest one decides.
            known = [w for w in waits if w[0] is not None]
            until, why = max(known, key=lambda w: w[0]) if known else waits[0]
            plans[num] = _plan("waiting", until, why=why)
        else:
            room = oauth.account_headroom(usage, models)
            if room is not None and room > 0:
                reset = parse_reset_ts(seven.get("resets_at")) if seven else None
                # Past a threshold the account keeps its own label but is never "use now".
                below = all(pct < line("7d" if label == "Weekly" else label) for label, pct, _ in watched)
                headroom[num] = (room, reset if reset is not None and reset > now else None, seven, below)

    def tie(num: str) -> tuple:
        return (num != active, _slot_key(num))

    eligible = [n for n in headroom if headroom[n][3] and not readings[n].standby]
    ranked = [n for n in eligible if headroom[n][1] is not None]
    winner, why = None, None
    if ranked:
        winner, why = min(ranked, key=lambda n: (headroom[n][1], *tie(n))), "7d resets soonest"
    elif eligible:
        winner, why = min(eligible, key=lambda n: (-headroom[n][0], *tie(n))), "most headroom"
    if winner is not None:
        plans[winner] = _plan("use-now", None, why=why)

    for num, (_room, reset, seven, _below) in headroom.items():
        if num == winner:
            continue
        result = pace.compute_pace(seven, fetched_at=readings[num].fetched_at) if seven else None
        total = pace.projected_total_pct(result) if result else None
        unused = None if total is None else max(0.0, 100.0 - total)
        if unused is not None and unused >= UNUSED_MIN_PCT:
            plans[num] = _plan("unused", reset, unused_pct=unused)
        else:
            plans[num] = _plan("later", None)
    return plans


def _plan(state: str, until: float | None, *, unused_pct: float | None = None, why: str | None = None) -> dict:
    return {"state": state, "until": until, "unused_pct": unused_pct, "why": why}
