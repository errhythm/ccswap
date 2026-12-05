"""Use plan: one label per account (``ccswap.use_plan``), its text row and JSON field."""

from __future__ import annotations

import time
from datetime import datetime, timezone

from ccswap import oauth
from ccswap.json_output import account_row
from ccswap.settings import GateThresholds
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
    assert plans["1"] == {"state": "blocked", "until": NOW + 3 * D, "unused_pct": None, "why": "7d"}
    assert plans["2"] == {"state": "waiting", "until": NOW + H, "unused_pct": None, "why": "5h at 100%"}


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


def test_auto_switch_thresholds_decide_what_counts_as_full():
    gates = GateThresholds(90.0, {})
    # 5h at 95% sits past the default auto-switch line: waiting, never "use now".
    plans = use_plans({"1": reading(five=95, seven_in=1 * D), "2": reading(five=0, seven_in=2 * D)}, NOW, gates)
    assert plans["1"]["state"] == "waiting" and plans["1"]["why"] == "5h at 95%"
    assert state(plans, "2") == "use-now"
    # A weekly at its threshold keeps a label but does not win.
    plans = use_plans({"1": reading(seven=92, seven_in=1 * D), "2": reading(seven=10, seven_in=2 * D)}, NOW, gates)
    assert state(plans, "2") == "use-now" and state(plans, "1") == "later"
    # Without gates only 100% is full.
    assert state(use_plans({"1": reading(five=95)}, NOW), "1") == "use-now"


def test_a_refused_probe_is_waiting_until_it_lifts():
    r = reading()
    r.usage["rejected"] = {"resets_at": iso(NOW + H)}
    plans = use_plans({"1": r}, NOW)
    assert plans["1"] == {"state": "waiting", "until": NOW + H, "unused_pct": None, "why": "limit reached"}


def test_ties_go_to_the_active_account_then_the_lowest_slot_in_any_order():
    tied = {"10": reading(seven_in=D), "2": reading(seven_in=D), "3": reading(seven_in=D)}
    assert state(use_plans(tied, NOW), "2") == "use-now"
    assert state(use_plans(dict(reversed(list(tied.items()))), NOW), "2") == "use-now"
    assert state(use_plans(tied, NOW, active="3"), "3") == "use-now"


def test_the_fallback_winner_says_most_headroom():
    plans = use_plans({"1": reading(seven=None), "2": reading(five=5, seven=None)}, NOW)
    assert plans["2"]["why"] == "most headroom"
    assert _usage_entry_lines(UsageEntry(last_good={"five_hour": win(5, H)}), None, plan=plans["2"])[-1].endswith(
        "use: now   most headroom")


def test_the_use_row_comes_before_the_login_row():
    entry = UsageEntry(last_good={"five_hour": win(5, H)})
    lines = _usage_entry_lines(entry, time.time() + H, plan=use_plans({"1": reading()}, NOW)["1"])
    assert "use:" in lines[-2] and "login" in lines[-1]


def test_a_watched_model_window_that_is_full_blocks():
    r = reading(seven_in=D)
    r.usage["scoped"] = [{"name": "Fable", "pct": 100.0, "resets_at": iso(NOW + 2 * D)}]
    other = reading(seven_in=2 * D)
    plans = use_plans({"1": r, "2": other}, NOW, models=("Fable",))
    assert plans["1"] == {"state": "blocked", "until": NOW + 2 * D, "unused_pct": None, "why": "Fable"}
    assert state(plans, "2") == "use-now"
    # Not watched: the model window does not decide.
    assert state(use_plans({"1": r, "2": other}, NOW), "1") == "use-now"


def test_a_model_window_past_its_threshold_cannot_win():
    r = reading(seven_in=D)
    r.usage["scoped"] = [{"name": "Fable", "pct": 95.0, "resets_at": iso(NOW + D)}]
    plans = use_plans({"1": r, "2": reading(seven_in=2 * D)}, NOW, GateThresholds(90.0, {}), models=("Fable",))
    assert state(plans, "2") == "use-now" and state(plans, "1") in ("later", "unused")


def test_a_weekly_cap_counts_as_the_limit():
    plans = use_plans({"1": reading(seven=50, seven_in=D), "2": reading(seven_in=2 * D)}, NOW, caps={"1": 50.0})
    assert plans["1"]["state"] == "blocked" and plans["1"]["why"] == "7d"
    assert state(plans, "2") == "use-now"


def test_waiting_lasts_until_the_later_of_5h_and_a_refused_probe():
    r = reading(five=95, five_in=H)
    r.usage["rejected"] = {"resets_at": iso(NOW + 2 * H)}
    plan = use_plans({"1": r}, NOW, GateThresholds(90.0, {}))["1"]
    assert (plan["state"], plan["until"], plan["why"]) == ("waiting", NOW + 2 * H, "limit reached")
    r.usage["rejected"] = {"resets_at": iso(NOW + H / 2)}
    plan = use_plans({"1": r}, NOW, GateThresholds(90.0, {}))["1"]
    assert (plan["until"], plan["why"]) == (NOW + H, "5h at 95%")


def test_a_5h_only_window_selection_ignores_the_weekly_threshold():
    gates = GateThresholds(90.0, {})
    plans = use_plans({"1": reading(seven=95, seven_in=D), "2": reading(seven_in=2 * D)}, NOW, gates, windows=("5h",))
    assert state(plans, "1") == "use-now"


def test_window_selection_scopes_thresholds_and_caps_but_not_a_real_limit():
    gates = GateThresholds(90.0, {})
    # 7d-only: a 5h at 95% is not watched, so it doesn't make the account wait.
    plans = use_plans({"1": reading(five=95, seven_in=D)}, NOW, gates, windows=("7d",))
    assert state(plans, "1") == "use-now"
    # ... but a 5h at a real 100% still waits.
    assert state(use_plans({"1": reading(five=100)}, NOW, gates, windows=("7d",)), "1") == "waiting"
    # 5h-only: a weekly cap is not applied, a real 100% weekly still blocks.
    plans = use_plans({"1": reading(seven=60, seven_in=D)}, NOW, gates, caps={"1": 50.0}, windows=("5h",))
    assert state(plans, "1") == "use-now"
    assert state(use_plans({"1": reading(seven=100)}, NOW, gates, windows=("5h",)), "1") == "blocked"


def test_several_full_windows_block_until_the_last_reset():
    r = reading(seven=100, seven_in=D)
    r.usage["scoped"] = [{"name": "Fable", "pct": 100.0, "resets_at": iso(NOW + 3 * D)}]
    plan = use_plans({"1": r}, NOW, models=("Fable",))["1"]
    assert (plan["state"], plan["until"], plan["why"]) == ("blocked", NOW + 3 * D, "Fable")


def test_unused_is_a_share_of_the_whole_week_even_with_a_cap():
    # Half the week gone, 20% used: on pace 40% of the week, so 60% unused.
    r = reading(seven=20, seven_in=3.5 * D)
    plans = use_plans({"1": reading(seven_in=D), "2": r}, NOW, caps={"2": 50.0})
    assert plans["2"]["state"] == "unused" and round(plans["2"]["unused_pct"]) == 60


def test_unused_threshold_boundary():
    winner = reading(seven_in=D)
    # 3.5 days in, 45% used projects 90% total: exactly 10% unused.
    at = use_plans({"1": winner, "2": _paced(45, 3.5)}, NOW)
    assert at["2"]["state"] == "unused"
    assert at["2"]["unused_pct"] == 10.0 and at["2"]["until"] == NOW + 3.5 * D
    below = use_plans({"1": winner, "2": _paced(45.5, 3.5)}, NOW)  # 9% unused
    assert below["2"] == {"state": "later", "until": None, "unused_pct": None, "why": None}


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
        snap = switcher.accounts_snapshot(fetch=set())
    assert rows[0]["usePlan"]["state"] == "use-now"
    assert "usePlan" not in rows[1]
    # The TUI and menu bar read the same labels from the snapshot.
    assert [a.use_plan and a.use_plan["state"] for a in snap.accounts] == ["use-now", None]
