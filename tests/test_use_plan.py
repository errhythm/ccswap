"""Use plan: one label per account (``ccswap.use_plan``), its text row and JSON field."""

from __future__ import annotations

from datetime import datetime, timezone

from ccswap import oauth
from ccswap.json_output import account_row
from ccswap.switcher import _usage_entry_lines
from ccswap.usage_store import UsageEntry
from ccswap.use_plan import UsePlanInput, use_plans

NOW = 1_800_000_000.0
H, D = 3600.0, 86400.0


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def win(pct, resets_in):
    return {"pct": pct, "resets_at": iso(NOW + resets_in)}


def reading(five=10, seven=20, five_in=2 * H, seven_in=3 * D, **kw):
    usage = {}
    if five is not None:
        usage["five_hour"] = win(five, five_in)
    if seven is not None:
        usage["seven_day"] = win(seven, seven_in)
    return UsePlanInput(usage, NOW, **kw)


def state(plans, n):
    return plans[n]["state"] if n in plans else None


def test_no_reading_or_disabled_has_no_label():
    plans = use_plans({"1": UsePlanInput(None, None), "2": reading(disabled=True), "3": UsePlanInput({}, NOW)}, NOW)
    assert plans == {}


def test_blocked_waiting_and_their_until():
    plans = use_plans({"1": reading(seven=100), "2": reading(five=100, five_in=H)}, NOW)
    assert plans["1"] == {"state": "blocked", "until": NOW + 3 * D, "unused_pct": None}
    assert plans["2"] == {"state": "waiting", "until": NOW + H, "unused_pct": None}


def test_blocked_beats_waiting():
    assert state(use_plans({"1": reading(five=100, seven=100)}, NOW), "1") == "blocked"


def test_passed_window_is_not_full():
    stale = reading(five=100, seven=100, five_in=-H, seven_in=-H)
    assert state(use_plans({"1": stale}, NOW), "1") != "blocked"
    assert state(use_plans({"1": stale}, NOW), "1") != "waiting"


def test_unknown_pct_is_neither_full_nor_headroom():
    assert use_plans({"1": reading(five=None, seven=None)}, NOW) == {}
    one = UsePlanInput({"five_hour": {"pct": None, "resets_at": iso(NOW + H)}, "seven_day": win(50, D)}, NOW)
    assert state(use_plans({"1": one}, NOW), "1") == "use-now"


def test_soonest_weekly_reset_is_use_now_ties_to_earliest_slot():
    plans = use_plans({"1": reading(seven_in=3 * D), "2": reading(seven_in=D), "3": reading(seven_in=D)}, NOW)
    assert state(plans, "2") == "use-now"
    assert state(plans, "1") != "use-now" and state(plans, "3") != "use-now"


def test_standby_never_use_now():
    plans = use_plans({"1": reading(seven_in=D, standby=True), "2": reading(seven_in=3 * D)}, NOW)
    assert state(plans, "2") == "use-now"
    assert state(plans, "1") != "use-now"


def test_only_standby_has_headroom_gives_no_use_now():
    plans = use_plans({"1": reading(standby=True)}, NOW)
    assert state(plans, "1") in ("later", "unused")


def test_blocked_account_does_not_win_even_with_soonest_reset():
    plans = use_plans({"1": reading(seven=100, seven_in=H), "2": reading(seven_in=3 * D)}, NOW)
    assert state(plans, "2") == "use-now"


def test_fallback_to_most_headroom_without_weekly_resets():
    a = UsePlanInput({"five_hour": win(60, H), "seven_day": {"pct": 10}}, NOW)
    b = UsePlanInput({"five_hour": win(20, H), "seven_day": {"pct": 30}}, NOW)
    c = UsePlanInput({"five_hour": win(20, H), "seven_day": {"pct": 30}}, NOW)
    plans = use_plans({"1": a, "2": b, "3": c}, NOW)
    assert state(plans, "2") == "use-now"  # 70% headroom, tie with 3 goes to slot 2
    assert state(plans, "1") == "later"


def _paced(actual, elapsed_days):
    """A reading `elapsed_days` into its week with `actual`% used."""
    return reading(seven=actual, seven_in=(7 - elapsed_days) * D)


def test_unused_threshold_boundary():
    winner = reading(seven_in=D)
    # 3.5 days in, 45% used projects 90% total: exactly 10% unused.
    at = use_plans({"1": winner, "2": _paced(45, 3.5)}, NOW)
    assert at["2"]["state"] == "unused"
    assert at["2"]["unused_pct"] == 10.0 and at["2"]["until"] == NOW + 3.5 * D
    below = use_plans({"1": winner, "2": _paced(45.5, 3.5)}, NOW)  # 9% unused
    assert below["2"] == {"state": "later", "until": None, "unused_pct": None}


def test_zero_usage_projects_all_unused():
    plans = use_plans({"1": reading(seven_in=D), "2": _paced(0, 3)}, NOW)
    assert plans["2"]["unused_pct"] == 100.0


def test_pace_unmeasurable_is_later():
    # Under a day into the week compute_pace gives None.
    plans = use_plans({"1": reading(seven_in=D), "2": _paced(1, 0.5)}, NOW)
    assert state(plans, "2") == "later"


# --- text row ---


def _lines(plan):
    entry = UsageEntry(last_good={"five_hour": win(10, H), "seven_day": win(20, 3 * D)}, fetched_at=NOW)
    return _usage_entry_lines(entry, None, plan=plan)


def test_text_rows_per_state():
    clock = oauth.format_reset(iso(NOW + H))[1]  # same formatter the row uses
    cases = [
        ({"state": "use-now", "until": None, "unused_pct": None}, "use: now   7d resets soonest"),
        ({"state": "waiting", "until": NOW + H, "unused_pct": None}, f"use: after {clock}   5h full"),
        ({"state": "blocked", "until": NOW + H, "unused_pct": None}, f"use: blocked until {clock}   7d full"),
        ({"state": "unused", "until": NOW + H, "unused_pct": 42.4}, f"use: ~42% of 7d unused at reset {clock}"),
        ({"state": "later", "until": None, "unused_pct": None}, "use: later"),
    ]
    for plan, expected in cases:
        last = _lines(plan)[-1]
        assert expected in last and last.count("└") == 1


def test_text_without_plan_is_unchanged():
    assert not any("use:" in line for line in _lines(None))
    assert len(_lines({"state": "later", "until": None, "unused_pct": None})) == len(_lines(None)) + 1


# --- JSON ---


def test_json_use_plan_field():
    plan = {"state": "unused", "until": NOW, "unused_pct": 42.46}
    row = account_row(1, "a@x.com", "", "", True, None, use_plan=plan)
    assert row["usePlan"] == {
        "state": "unused",
        "until": datetime.fromtimestamp(NOW, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "unusedPct": 42.5,
    }
    now_row = account_row(1, "a@x.com", "", "", True, None, use_plan={"state": "use-now", "until": None, "unused_pct": None})
    assert now_row["usePlan"] == {"state": "use-now", "until": None, "unusedPct": None}
    assert "usePlan" not in account_row(1, "a@x.com", "", "", True, None)


def test_list_accounts_judges_the_decision_reading(temp_home, sample_sequence_data):
    """A stale reading (decision_value None) never gets a label; a fresh one does."""
    import time
    from unittest.mock import patch

    from ccswap.switcher import ClaudeAccountSwitcher

    switcher = ClaudeAccountSwitcher()
    switcher._setup_directories()
    switcher._write_json(switcher.sequence_file, sample_sequence_data)
    now = time.time()
    usage = {
        "five_hour": {"pct": 10, "resets_at": iso(now + 2 * H)},
        "seven_day": {"pct": 20, "resets_at": iso(now + 3 * D)},
    }
    entries = {
        "1": UsageEntry(last_good=usage, fetched_at=now, age_s=0.0),
        "2": UsageEntry(last_good=usage, fetched_at=now - 3600, age_s=3600.0),
    }
    info = [(n, f"a{n}@x.com", "", "", n == 1, "", "") for n in (1, 2)]
    with patch.object(switcher, "_build_accounts_info", return_value=info), \
         patch.object(switcher, "_collect_usage_entries", return_value=entries):
        rows = switcher.list_accounts(json_output=True)["accounts"]
    assert rows[0]["usePlan"]["state"] == "use-now"
    assert "usePlan" not in rows[1]
