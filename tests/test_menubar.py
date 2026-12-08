"""Tests for the menu bar module.

These tests never import or run rumps/AppKit. They exercise the pure helpers
(settings store, title/label formatting, usage/snapshot adapters, log parsing)
only — the auto-switch engine itself lives in ``ccswap.autoswitch`` and is
tested there.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import threading
import plistlib
import sys
from pathlib import Path

import pytest

from ccswap import menubar, oauth
from ccswap.autoswitch import ErrorEvent
from ccswap.exceptions import ClaudeSwitchError
from ccswap.menubar import ENGINE_ERROR_REPEAT_S, should_surface_engine_error
from ccswap.switcher import USAGE_API_KEY, USAGE_RELOGIN_REQUIRED


# --- notification identity -----------------------------------------------------

def test_notification_identity_creates_and_preserves_info_plist(tmp_path: Path):
    executable = tmp_path / "bin" / "python3"
    executable.parent.mkdir()
    info = executable.parent / "Info.plist"
    info.write_bytes(plistlib.dumps({"ExistingKey": "kept"}))

    result = menubar.ensure_notification_identity(executable, platform="darwin")

    assert result == info
    data = plistlib.loads(info.read_bytes())
    assert data["CFBundleIdentifier"] == "com.ccswap.menubar"
    assert data["CFBundleName"] == "claude-swap"
    assert data["ExistingKey"] == "kept"


def test_notification_identity_heals_corrupt_info_plist(tmp_path: Path):
    executable = tmp_path / "bin" / "python3"
    executable.parent.mkdir()
    info = executable.parent / "Info.plist"
    # truncated XML plist: plistlib raises ExpatError, not InvalidFileException
    info.write_bytes(
        b'<?xml version="1.0" encoding="UTF-8"?>\n'
        b'<plist version="1.0"><dict><key>CFBundle'
    )

    result = menubar.ensure_notification_identity(executable, platform="darwin")

    assert result == info
    data = plistlib.loads(info.read_bytes())
    assert data["CFBundleIdentifier"] == "com.ccswap.menubar"
    assert data["CFBundleName"] == "claude-swap"
    assert not (executable.parent / "Info.plist.tmp").exists()


def test_notification_identity_is_noop_off_macos(tmp_path: Path):
    executable = tmp_path / "bin" / "python3"
    assert menubar.ensure_notification_identity(
        executable, platform="linux"
    ) is None
    assert not (executable.parent / "Info.plist").exists()


# --- settings ------------------------------------------------------------------

def test_settings_defaults_when_file_missing(tmp_path: Path):
    s = menubar.MenuBarSettings.load(tmp_path)
    assert s.show_account_name is True
    assert s.title_pct == "both"
    assert s.refresh_interval == 60
    assert s.auto_switch_enabled is False
    assert s.codex_auto_switch_enabled is False
    assert s.style == "popover"
    assert s.title_provider == "claude"


def test_settings_round_trip(tmp_path: Path):
    original = menubar.MenuBarSettings(
        style="classic",
        title_provider="auto",
        show_account_name=False,
        title_pct="5h",
        refresh_interval=300,
        auto_switch_enabled=True,
        codex_auto_switch_enabled=True,
    )
    original.save(tmp_path)
    assert menubar.MenuBarSettings.load(tmp_path) == original


def test_settings_save_keeps_only_non_defaults_in_settings_json(tmp_path: Path):
    menubar.MenuBarSettings(title_provider="agy").save(tmp_path)
    raw = json.loads((tmp_path / "settings.json").read_text())
    assert raw["menubar"] == {"titleProvider": "agy"}


def test_settings_save_is_atomic(tmp_path: Path, monkeypatch):
    # The CLI and the running menu bar share settings.json, and a torn write
    # reads back as defaults (auto-switch off), so save() must not write in place.
    from ccswap import settings

    calls = []
    monkeypatch.setattr(settings, "atomic_write_json", lambda path, data: calls.append(path))
    menubar.MenuBarSettings(auto_switch_enabled=True).save(tmp_path)
    assert calls == [tmp_path / "settings.json"]


def test_settings_corrupt_file_falls_back_to_defaults(tmp_path: Path):
    (tmp_path / "settings.json").write_text("{ this is not json", encoding="utf-8")
    assert menubar.MenuBarSettings.load(tmp_path) == menubar.MenuBarSettings()


def test_settings_ignores_unknown_and_bad_values(tmp_path: Path):
    (tmp_path / "settings.json").write_text(
        json.dumps({"menubar": {
            "refreshInterval": "fast", "bogus": 1, "showAccountName": False,
            "titleProvider": "nope", "style": "classic",
        }}),
        encoding="utf-8",
    )
    s = menubar.MenuBarSettings.load(tmp_path)
    assert s.refresh_interval == 60 and s.title_provider == "claude"
    assert s.show_account_name is False and s.style == "classic"


def test_legacy_menubar_settings_file_is_imported_once(tmp_path: Path):
    legacy = tmp_path / "menubar_settings.json"
    legacy.write_text(json.dumps({"title_pct": "5h", "auto_switch_enabled": True, "refresh_interval": "x"}))
    s = menubar.MenuBarSettings.load(tmp_path)
    assert s.title_pct == "5h" and s.auto_switch_enabled is True and s.refresh_interval == 60
    raw = json.loads((tmp_path / "settings.json").read_text())
    assert raw["menubar"] == {"titlePct": "5h", "autoSwitch": True}
    assert legacy.exists()  # kept for older versions
    legacy.write_text(json.dumps({"title_pct": "off"}))  # ignored from now on
    assert menubar.MenuBarSettings.load(tmp_path).title_pct == "5h"


def test_menubar_keys_are_ccswap_config_settings(tmp_path: Path):
    from ccswap import settings

    settings.set_setting(tmp_path, "menubar.titleProvider", "codex")
    assert menubar.MenuBarSettings.load(tmp_path).title_provider == "codex"
    with pytest.raises(Exception):
        settings.set_setting(tmp_path, "menubar.style", "bogus")


# --- title provider ------------------------------------------------------------

_AGY_USAGE = {"scoped": [
    {"name": "Gemini · 5h", "group": "Gemini", "window": "5h", "pct": 12.0},
    {"name": "Gemini · weekly", "group": "Gemini", "window": "weekly", "pct": 40.0},
    {"name": "Claude · 5h", "group": "Claude", "window": "5h", "pct": 30.0},
]}


def test_resolve_title_provider_explicit_setting_wins():
    assert menubar.resolve_title_provider("codex", {"claude": {"five_hour": {"pct": 99}}}) == "codex"


def test_resolve_title_provider_auto_picks_fullest_with_registry_order_ties():
    actives = {"claude": {"five_hour": {"pct": 50}}, "codex": {"weekly": {"pct": 80}}, "agy": _AGY_USAGE}
    assert menubar.resolve_title_provider("auto", actives) == "codex"
    tie = {"claude": {"five_hour": {"pct": 80}}, "codex": {"weekly": {"pct": 80}}}
    assert menubar.resolve_title_provider("auto", tie) == "claude"


def test_resolve_title_provider_auto_counts_rejected_and_scoped_only():
    assert menubar.resolve_title_provider(
        "auto", {"claude": {"five_hour": {"pct": 99}}, "codex": {"rejected": {}}}
    ) == "codex"
    assert menubar.resolve_title_provider("auto", {"claude": None, "agy": _AGY_USAGE}) == "agy"


def test_resolve_title_provider_auto_without_numbers():
    assert menubar.resolve_title_provider("auto", {"codex": None, "agy": None}) == "codex"
    assert menubar.resolve_title_provider("auto", {}) == "claude"


def test_format_title_uses_scoped_maxima_for_antigravity():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="both")
    assert menubar.format_title("a@x.io", _AGY_USAGE, s, now=0) == f"{menubar.ICON} 30% · 40%"


def test_format_title_without_icon_has_no_provider_tag():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="5h")
    title = menubar.format_title("a@x.io", {"five_hour": {"pct": 42.0}}, s, now=0, icon=False)
    assert title == "42%"


def test_antigravity_title_ignores_buckets_past_their_reset():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="both")
    past = _iso(-3600)
    live = _iso(3600)
    usage = {"scoped": [
        {"name": "Gemini · 5h", "group": "Gemini", "window": "5h", "pct": 70.0, "resets_at": past},
        {"name": "Claude · 5h", "group": "Claude", "window": "5h", "pct": 30.0, "resets_at": live},
        {"name": "Gemini · weekly", "group": "Gemini", "window": "weekly", "pct": 90.0, "resets_at": past},
    ]}
    # The 70% belongs to a bucket that ended; the weekly side has no live bucket left.
    assert menubar.format_title("a@x.io", usage, s, now=_NOW) == f"{menubar.ICON} 30% · ?"


def test_single_instance_lock_refuses_a_second_menu_bar(tmp_path: Path):
    first = menubar.acquire_single_instance(tmp_path)
    try:
        with pytest.raises(ClaudeSwitchError, match="already running"):
            menubar.acquire_single_instance(tmp_path)
    finally:
        first.release()


def test_single_instance_lock_waits_for_the_menu_bar_it_replaces(tmp_path: Path, monkeypatch):
    from ccswap.menubar_controller import RELAUNCH_ENV

    first = menubar.acquire_single_instance(tmp_path)
    threading.Timer(0.3, first.release).start()
    monkeypatch.setenv(RELAUNCH_ENV, "1")
    second = menubar.acquire_single_instance(tmp_path)
    second.release()
    assert RELAUNCH_ENV not in os.environ  # consumed: a later start doesn't wait


_USAGE = {
    "five_hour": {"pct": 42.0},
    "seven_day": {"pct": 18.0},
    "spend": {"pct": 30.0, "used": 3.0, "limit": 10.0},
}


# --- usage display helpers -----------------------------------------------------

def test_tightest_pct_uses_max_window():
    assert menubar.tightest_pct(_USAGE) == 42.0


def test_tightest_pct_none_for_non_dict_or_empty():
    assert menubar.tightest_pct("no credentials") is None
    assert menubar.tightest_pct(None) is None
    assert menubar.tightest_pct({"spend": {"pct": 90.0}}) is None  # no 5h/7d


def test_usage_summary_dict():
    assert menubar.usage_summary(_USAGE) == "5h 42% · 7d 18% · $ 30%"


def test_usage_summary_partial_windows():
    assert menubar.usage_summary({"five_hour": {"pct": 5.0}}) == "5h 5%"


def test_usage_summary_codex_weekly_and_banked_resets():
    usage = {
        "weekly": {"pct": 42.0},
        "reset_credits": {
            "available": 3,
            "expires_at": _iso(2 * 86400),
        },
    }
    assert menubar.usage_summary(usage, _NOW) == (
        "Weekly 42% · Resets 3 (expires 2d 0h)"
    )


def test_usage_summary_codex_credit_allowance():
    usage = {
        "weekly": {"pct": 42.0},
        "credits": {"has_credits": True, "balance": 2500.0},
        "credit_allowance": {
            "remaining": 4678.44787979126,
            "limit": 5000.0,
        },
    }
    assert menubar.usage_summary(usage) == (
        "Weekly 42% · Credits 2,500.00 · Allowance 4,678.45 left"
    )


def test_usage_summary_no_credits_wins_over_zero_balance():
    usage = {"credits": {"has_credits": False, "balance": 0.0}}
    assert menubar.usage_summary(usage) == "Credits none"
    assert menubar.usage_summary(
        {"credits": {"has_credits": False, "limit_reached": True}}
    ) == "Credits limit reached"
    assert menubar.usage_summary(
        {"credits": {"has_credits": False, "unlimited": True}}
    ) == "Credits unlimited"


def test_usage_summary_includes_scoped_model_limits():
    # Per-model weekly limits (e.g. Fable) come through as usage["scoped"], after
    # 5h/7d and before spend.
    usage = {
        "five_hour": {"pct": 82.0},
        "seven_day": {"pct": 12.0},
        "scoped": [{"name": "Fable", "pct": 4.0}],
        "spend": {"pct": 30.0},
    }
    assert menubar.usage_summary(usage) == "5h 82% · 7d 12% · Fable 4% · $ 30%"


def test_usage_summary_leads_with_a_probe_rejection():
    usage = {
        "five_hour": {"pct": 20.0},
        "seven_day": {"pct": 30.0},
        "rejected": {
            "retry_after_s": 3600.0,
            "resets_at": _dt.datetime.fromtimestamp(
                _NOW + 3600, tz=_dt.timezone.utc
            ).isoformat(),
        },
    }
    assert menubar.usage_summary(usage, _NOW) == "rejected (!) (1h 0m) · 5h 20% · 7d 30%"


def test_usage_summary_scoped_over_limit_marker():
    usage = {"scoped": [{"name": "Fable", "pct": 100.0}]}
    assert menubar.usage_summary(usage) == "Fable 100% (!)"


def test_usage_summary_scoped_multiple_and_countdown():
    usage = {
        "scoped": [
            {"name": "Fable", "pct": 4.0, "resets_at": _iso(2 * 3600)},
            {"name": "Opus", "pct": 55.0},
        ],
    }
    assert menubar.usage_summary(usage, _NOW) == "Fable 4% (2h 0m) · Opus 55%"


def test_usage_summary_string_sentinel_passthrough():
    assert menubar.usage_summary("no credentials") == "no credentials"


def test_usage_summary_none():
    assert menubar.usage_summary(None) == "usage unavailable"


def test_usage_summary_seven_day_ahead_of_pace_marker():
    # 1 day elapsed of the week, 50% used -> far ahead of the ~14% expected.
    usage = {"seven_day": {"pct": 50.0, "resets_at": _iso(6 * 86400)}}
    out = menubar.usage_summary(usage, _NOW, fetched_at=_NOW)
    assert out == "7d 50% (ahead) (6d 0h)"


def test_usage_summary_five_hour_never_shows_pace_marker():
    usage = {"five_hour": {"pct": 90.0, "resets_at": _iso(4 * 3600)}}
    out = menubar.usage_summary(usage, _NOW, fetched_at=_NOW)
    assert "ahead" not in out


def test_usage_summary_scoped_ahead_of_pace_marker():
    usage = {"scoped": [{"name": "Fable", "pct": 50.0, "resets_at": _iso(6 * 86400)}]}
    out = menubar.usage_summary(usage, _NOW, fetched_at=_NOW)
    assert out == "Fable 50% (ahead) (6d 0h)"


def test_usage_summary_maxed_scoped_marker_wins_over_pace():
    # At/over the limit shows "(!)" — the more urgent signal — not "(ahead)".
    usage = {"scoped": [{"name": "Fable", "pct": 100.0, "resets_at": _iso(6 * 86400)}]}
    out = menubar.usage_summary(usage, _NOW, fetched_at=_NOW)
    assert "(!)" in out
    assert "ahead" not in out


def test_usage_summary_no_pace_marker_without_fetched_at():
    usage = {"seven_day": {"pct": 50.0, "resets_at": _iso(6 * 86400)}}
    out = menubar.usage_summary(usage, _NOW)
    assert "ahead" not in out


def test_usage_summary_no_pace_marker_on_a_window_past_its_reset():
    # The stored 95% describes the week that ended (stale cache, not refetched
    # since the reset): no figure, so nothing to call ahead of pace.
    usage = {"seven_day": {"pct": 95.0, "resets_at": _iso(-3 * 86400)}}
    assert menubar.usage_summary(usage, _NOW, fetched_at=_NOW - 4 * 86400) == "7d ?"


def test_usage_summary_scoped_no_marker_on_a_window_past_its_reset():
    # Neither "(ahead)" nor the at-limit "(!)" outlives the window it was read in.
    for pct in (95.0, 100.0):
        usage = {"scoped": [{"name": "Fable", "pct": pct, "resets_at": _iso(-3 * 86400)}]}
        assert menubar.usage_summary(usage, _NOW, fetched_at=_NOW - 4 * 86400) == "Fable ?"


def test_format_account_label():
    label = menubar.format_account_label(2, "loc@papaya.asia", _USAGE)
    assert label == "2  loc@papaya.asia  5h 42% · 7d 18% · $ 30%"


def test_use_plan_text():
    at = 1796803200.0  # 2026-12-09 08:00 UTC
    assert menubar.use_plan_text({"state": "use-now"}) == "use now"
    assert menubar.use_plan_text({"state": "waiting", "until": at}).startswith("after ")
    assert menubar.use_plan_text({"state": "blocked", "until": None}) == "blocked until ?"
    assert menubar.use_plan_text({"state": "unused", "until": at}) is None
    assert menubar.use_plan_text(None) is None and menubar.use_plan_text({"until": at}) is None
    label = menubar.format_account_label(2, "loc@papaya.asia", _USAGE, use_plan={"state": "use-now"})
    assert label == "2  loc@papaya.asia  5h 42% · 7d 18% · $ 30% · use now"


def test_usage_summary_spend_off_and_binding():
    far = "2099-01-01T00:00:00+00:00"  # current_binding reads the real clock
    base = {"five_hour": {"pct": 50, "resets_at": far}, "seven_day": {"pct": 20, "resets_at": far}}
    assert menubar.usage_summary(
        {**base, "spend_off": {"reason": "out_of_credits"}}, _NOW).endswith("$ off (out of credits)")
    assert menubar.usage_summary(
        {**base, "spend_off": {"user_disabled": True}}, _NOW).endswith("$ off (turned off)")
    assert menubar.usage_summary({**base, "spend_off": {}}, _NOW).endswith("$ off")
    capped = {**base, "spend": {"pct": 100.0, "used": 5, "limit": 5, "limit_reached": True}}
    assert menubar.usage_summary(capped, _NOW).endswith("$ 100% (!)")
    marked = menubar.usage_summary({**base, "binding": "7d"})
    assert "7d 20% (binding)" in marked and "5h 50% (binding)" not in marked


def test_format_account_label_with_alias():
    label = menubar.format_account_label(2, "loc@papaya.asia", _USAGE, alias="dev")
    assert label == "2  dev  (loc@papaya.asia)  5h 42% · 7d 18% · $ 30%"


def test_format_account_label_disabled_marker():
    label = menubar.format_account_label(2, "loc@papaya.asia", _USAGE, disabled=True)
    assert label == "2  loc@papaya.asia  (disabled)  5h 42% · 7d 18% · $ 30%"


def test_format_account_label_login_due():
    now = 1_000_000.0
    label = menubar.format_account_label(
        2, "loc@papaya.asia", _USAGE, now=now, login_expires_at=now + 5 * 86400 + 12 * 3600
    )
    assert label == "2  loc@papaya.asia  5h 42% · 7d 18% · $ 30% · re-login in 5d 12h"


def test_format_account_label_login_not_due_yet_says_nothing():
    now = 1_000_000.0
    label = menubar.format_account_label(
        2, "loc@papaya.asia", _USAGE, now=now, login_expires_at=now + 23 * 86400
    )
    assert label == "2  loc@papaya.asia  5h 42% · 7d 18% · $ 30%"


def test_format_account_label_login_unknown_says_nothing():
    label = menubar.format_account_label(2, "loc@papaya.asia", _USAGE, login_expires_at=None)
    assert label == "2  loc@papaya.asia  5h 42% · 7d 18% · $ 30%"


def test_format_account_label_login_past():
    now = 1_000_000.0
    label = menubar.format_account_label(
        2, "loc@papaya.asia", _USAGE, now=now, login_expires_at=now - 60
    )
    assert label == "2  loc@papaya.asia  5h 42% · 7d 18% · $ 30% · re-login needed"


def test_format_account_label_quarantined_row_already_says_it():
    # The sentinel text is the row's usage summary; no second "re-login".
    now = 1_000_000.0
    label = menubar.format_account_label(
        2, "loc@papaya.asia", menubar.SENTINEL_NOTES[USAGE_RELOGIN_REQUIRED],
        now=now, login_expires_at=now - 60, quarantined=True,
    )
    assert label == "2  loc@papaya.asia  re-login needed"


def test_format_account_label_usage_unavailable_still_carries_the_note():
    now = 1_000_000.0
    label = menubar.format_account_label(
        2, "loc@papaya.asia", None, now=now, login_expires_at=now + 5 * 3600 + 7 * 60
    )
    assert label == "2  loc@papaya.asia  usage unavailable · re-login in 5h 7m"


# --- usage logging -------------------------------------------------------------

def test_format_usage_log_full():
    usage = {
        "five_hour": {"pct": 35.0, "clock": "06:59"},
        "seven_day": {"pct": 55.0, "clock": "Jun 29 21:59"},
    }
    assert menubar.format_usage_log("a@x.com", usage) == (
        "usage a@x.com: 5h 35% (resets 06:59) · 7d 55% (resets Jun 29 21:59)"
    )


def test_format_usage_log_without_clock():
    usage = {"five_hour": {"pct": 0.0}, "seven_day": {"pct": 12.0}}
    assert menubar.format_usage_log("a@x.com", usage) == "usage a@x.com: 5h 0% · 7d 12%"


def test_format_usage_log_partial_window():
    usage = {"seven_day": {"pct": 12.0, "clock": "Jul 3"}}
    assert menubar.format_usage_log("a@x.com", usage) == "usage a@x.com: 7d 12% (resets Jul 3)"


def test_format_usage_log_none_when_no_numeric_window():
    assert menubar.format_usage_log("a@x.com", None) is None
    assert menubar.format_usage_log("a@x.com", "rate limited") is None
    assert menubar.format_usage_log("a@x.com", {"spend": {"pct": 5.0}}) is None


def test_usage_log_key_ignores_clock_tracks_pct():
    u1 = {"five_hour": {"pct": 35.0, "clock": "06:59"}, "seven_day": {"pct": 55.0}}
    u2 = {"five_hour": {"pct": 35.0, "clock": "07:59"}, "seven_day": {"pct": 55.0}}
    u3 = {"five_hour": {"pct": 36.0}, "seven_day": {"pct": 55.0}}
    assert menubar._usage_log_key(u1) == menubar._usage_log_key(u2)  # clock-only change
    assert menubar._usage_log_key(u1) != menubar._usage_log_key(u3)  # pct change
    assert menubar._usage_log_key(None) == (None, None)


# --- title ---------------------------------------------------------------------

def test_format_title_flags_a_rejected_active_account():
    s = menubar.MenuBarSettings(show_account_name=True, title_pct="5h")
    usage = {**_USAGE, "rejected": {"retry_after_s": None, "resets_at": None}}
    assert menubar.format_title("loc@papaya.asia", usage, s) == "⇄ loc · rejected (!) · 42%"


def test_format_title_name_and_5h():
    s = menubar.MenuBarSettings(show_account_name=True, title_pct="5h")
    assert menubar.format_title("loc@papaya.asia", _USAGE, s) == "⇄ loc · 42%"


def test_format_title_prefers_alias_over_local_part():
    s = menubar.MenuBarSettings(show_account_name=True, title_pct="off")
    assert menubar.format_title("loc@papaya.asia", _USAGE, s, alias="dev") == "⇄ dev"


def test_format_title_name_only_when_pct_off():
    s = menubar.MenuBarSettings(show_account_name=True, title_pct="off")
    assert menubar.format_title("loc@papaya.asia", _USAGE, s) == "⇄ loc"


def test_format_title_5h_only():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="5h")
    assert menubar.format_title("loc@papaya.asia", _USAGE, s) == "⇄ 42%"


def test_format_title_7d_only():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="7d")
    assert menubar.format_title("loc@papaya.asia", _USAGE, s) == "⇄ 18%"


def test_format_title_both_windows():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="both")
    assert menubar.format_title("loc@papaya.asia", _USAGE, s) == "⇄ 42% · 18%"


def test_format_title_both_windows_with_name():
    s = menubar.MenuBarSettings(show_account_name=True, title_pct="both")
    assert menubar.format_title("loc@papaya.asia", _USAGE, s) == "⇄ loc · 42% · 18%"


def test_format_title_icon_only_when_off():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="off")
    assert menubar.format_title("loc@papaya.asia", _USAGE, s) == "⇄"


def test_format_title_scoped_appends_model_limits():
    # title_pct="off" + title_scoped gives a title tracking only the scoped model
    s = menubar.MenuBarSettings(show_account_name=True, title_pct="off", title_scoped=True)
    usage = {**_USAGE, "scoped": [{"name": "Fable", "pct": 55.0}]}
    assert menubar.format_title("loc@papaya.asia", usage, s) == "⇄ loc · Fable 55%"


def test_format_title_scoped_after_windows_multiple_models():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="both", title_scoped=True)
    usage = {
        **_USAGE,
        "scoped": [{"name": "Fable", "pct": 55.0}, {"name": "Opus", "pct": 7.0}],
    }
    assert menubar.format_title("loc@papaya.asia", usage, s) == "⇄ 42% · 18% · Fable 55% · Opus 7%"


def test_format_title_scoped_off_by_default():
    # default settings ignore scoped windows entirely
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="off")
    usage = {**_USAGE, "scoped": [{"name": "Fable", "pct": 55.0}]}
    assert not s.title_scoped
    assert menubar.format_title("loc@papaya.asia", usage, s) == "⇄"


def test_format_title_icon_only_when_no_active_account():
    s = menubar.MenuBarSettings(show_account_name=True, title_pct="both")
    assert menubar.format_title(None, None, s) == "⇄"


def test_format_title_truncates_long_local_part():
    s = menubar.MenuBarSettings(show_account_name=True, title_pct="off")
    title = menubar.format_title("averylonglocalpart@example.com", None, s)
    assert title == "⇄ averylonglo*"  # 12 chars: 11 letters + asterisk marker


def test_format_title_both_drops_unavailable_windows():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="both")
    assert menubar.format_title("loc@x.com", "no credentials", s) == "⇄"


def test_format_title_both_keeps_available_window():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="both")
    # only 5h present -> 7d dropped, no trailing separator
    assert menubar.format_title("loc@x.com", {"five_hour": {"pct": 9.0}}, s) == "⇄ 9%"


def test_format_title_and_summary_with_a_null_five_hour_window():
    # Ultra accounts have no 5-hour limit; the usage API reports the window as null.
    usage = oauth.build_usage_result({"five_hour": None, "seven_day": {"utilization": 25.0}})
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="both")
    assert menubar.format_title("loc@x.com", usage, s) == "⇄ 25%"
    assert menubar.usage_summary(usage) == "7d 25%"


# --- reset-time helpers --------------------------------------------------------

def test_resets_at_ts_orders_and_handles_missing():
    early = {"resets_at": "2026-06-24T07:00:00+00:00"}
    late = {"resets_at": "2026-06-26T07:00:00+00:00"}
    assert menubar._resets_at_ts(early) < menubar._resets_at_ts(late)
    assert menubar._resets_at_ts({"pct": 5.0}) == float("inf")   # no resets_at
    assert menubar._resets_at_ts({"resets_at": "garbage"}) == float("inf")
    assert menubar._resets_at_ts(None) == float("inf")


_NOW = 1_000_000.0


def _iso(delta_s):  # ISO-8601 for _NOW + delta_s, UTC
    return _dt.datetime.fromtimestamp(_NOW + delta_s, _dt.timezone.utc).isoformat()


def test_live_countdown_formats_from_resets_at():
    assert menubar._live_countdown({"resets_at": _iso(9 * 3600 + 5 * 60)}, _NOW) == "9h 5m"
    assert menubar._live_countdown({"resets_at": _iso(86400 + 19 * 3600)}, _NOW) == "1d 19h"
    assert menubar._live_countdown({"resets_at": _iso(34 * 60)}, _NOW) == "34m"


def test_live_countdown_none_when_passed_or_missing():
    assert menubar._live_countdown({"resets_at": _iso(-60)}, _NOW) is None   # already reset
    assert menubar._live_countdown({"pct": 5.0}, _NOW) is None               # no resets_at
    assert menubar._live_countdown("no credentials", _NOW) is None


def test_usage_summary_live_countdown_from_resets_at():
    usage = {
        "five_hour": {"pct": 42.0, "resets_at": _iso(2 * 3600 + 33 * 60)},
        "seven_day": {"pct": 18.0, "resets_at": _iso(86400 + 19 * 3600)},
        "spend": {"pct": 30.0},
    }
    assert menubar.usage_summary(usage, _NOW) == "5h 42% (2h 33m) · 7d 18% (1d 19h) · $ 30%"


def test_usage_summary_omits_countdown_when_missing():
    usage = {"five_hour": {"pct": 53.0}, "seven_day": {"pct": 8.0}}
    assert menubar.usage_summary(usage, _NOW) == "5h 53% · 7d 8%"


# --- switch-history log parsing ------------------------------------------------

_SWITCH_LOG = (
    "2026-06-27 00:57:50,178 - INFO - Switched from account 1 to 3\n"
    "2026-06-27 02:06:21,302 - INFO - usage a@x.com: 5h 10%\n"
    "2026-06-27 02:10:00,000 - INFO - Switched from account 3 to 1\n"
)


def test_parse_switch_history_most_recent_first():
    assert menubar.parse_switch_history(_SWITCH_LOG) == [
        "3 → 1   2026-06-27 02:10",
        "1 → 3   2026-06-27 00:57",
    ]


def test_parse_switch_history_respects_limit():
    lines = "\n".join(
        f"2026-06-27 0{i}:00:00,000 - INFO - Switched from account 1 to 2"
        for i in range(1, 6)
    )
    out = menubar.parse_switch_history(lines, limit=2)
    assert len(out) == 2
    assert out[0] == "1 → 2   2026-06-27 05:00"  # newest first


def test_parse_switch_history_empty_or_no_matches():
    assert menubar.parse_switch_history("") == []
    assert menubar.parse_switch_history("nothing relevant here") == []


# --- snapshot adapter (fakes for AccountsSnapshot / UsageEntry) -----------------

class _FakeEntry:
    def __init__(self, sentinel=None, last_good=None, fetched_at=None):
        self.sentinel = sentinel
        self.last_good = last_good
        self.fetched_at = fetched_at


class _FakeAcct:
    def __init__(
        self, number, email, is_active, usage, alias="", disabled=False, login_expires_at=None
    ):
        self.number = number
        self.email = email
        self.is_active = is_active
        self.usage = usage
        self.alias = alias
        self.disabled = disabled
        self.login_expires_at = login_expires_at


class _FakeSnap:
    def __init__(self, accounts):
        self.accounts = accounts


def test_account_display_usage_sentinel_note_last_good_or_none():
    assert menubar._account_display_usage(
        _FakeEntry(sentinel=USAGE_API_KEY)
    ) == menubar.SENTINEL_NOTES[USAGE_API_KEY]
    lg = {"five_hour": {"pct": 5.0}}
    assert menubar._account_display_usage(_FakeEntry(last_good=lg)) == lg
    assert menubar._account_display_usage(_FakeEntry()) is None


def test_adapt_snapshot_shape_and_active_selection():
    # _adapt_snapshot is a pure transform of an AccountsSnapshot (the fetch
    # pacing now lives in SnapshotSource, tested separately).
    lg = {"five_hour": {"pct": 10.0}, "seven_day": {"pct": 20.0}}
    accts = [
        _FakeAcct(
            "1", "a@x.com", True, _FakeEntry(last_good=lg, fetched_at=123.0), login_expires_at=456.0
        ),
        _FakeAcct(
            "2", "b@x.com", False, _FakeEntry(sentinel=USAGE_API_KEY), disabled=True
        ),
        _FakeAcct(
            "3", "c@x.com", False, _FakeEntry(sentinel=USAGE_RELOGIN_REQUIRED)
        ),
    ]
    snap = menubar._adapt_snapshot(_FakeSnap(accts))
    assert snap["active_email"] == "a@x.com"
    assert snap["active_usage"] == lg
    assert snap["active_alias"] == ""
    # (num, email, is_active, display_usage, last_good, alias, disabled, fetched_at, login_expires_at, quarantined)
    assert snap["accounts"][0] == ("1", "a@x.com", True, lg, lg, "", False, 123.0, 456.0, False)
    # sentinel account: display is the human note, last_good/fetched_at are None; disabled carried through
    assert snap["accounts"][1] == (
        "2", "b@x.com", False, menubar.SENTINEL_NOTES[USAGE_API_KEY], None, "", True, None, None, False,
    )
    # the re-login sentinel is the one that marks the account quarantined
    assert snap["accounts"][2][9] is True


def test_adapt_snapshot_empty():
    assert menubar._adapt_snapshot(_FakeSnap([])) == menubar.EMPTY_SNAPSHOT


def test_take_worker_snapshot_bypasses_store_only_on_explicit_refresh():
    calls = []

    class _FakeSource:
        def take(self, *, full=False, store_only=False):
            calls.append((full, store_only))
            return _FakeSnap([])

    source = _FakeSource()
    _, store_only = menubar._take_worker_snapshot(
        source, full=False, has_engine=True
    )
    assert store_only is True
    assert calls[-1] == (False, True)

    _, store_only = menubar._take_worker_snapshot(
        source, full=True, has_engine=True
    )
    assert store_only is False
    assert calls[-1] == (True, False)

    _, store_only = menubar._take_worker_snapshot(
        source, full=False, has_engine=False
    )
    assert store_only is False
    assert calls[-1] == (False, False)


# --- a window whose recorded reset has passed ----------------------------------

def test_usage_summary_shows_no_figure_for_a_window_past_its_reset():
    usage = {
        "five_hour": {"pct": 19.0, "resets_at": _iso(-43 * 3600)},
        "seven_day": {"pct": 22.0, "resets_at": _iso(3 * 86400)},
    }
    assert menubar.usage_summary(usage, _NOW) == "5h ? · 7d 22% (3d 0h)"


def test_usage_summary_does_not_project_a_passed_weekly_reset():
    # No 0% and no next reset worked out from a 7-day cadence: nothing has
    # been read since the reset, so nothing is claimed about the new week.
    usage = {
        "five_hour": {"pct": 10.0},
        "seven_day": {"pct": 95.0, "resets_at": _iso(-86400)},
    }
    assert menubar.usage_summary(usage, _NOW) == "5h 10% · 7d ?"
    weeks_ago = {"seven_day": {"pct": 80.0, "resets_at": _iso(-10 * 86400)}}
    assert menubar.usage_summary(weeks_ago, _NOW) == "7d ?"
    codex = {"weekly": {"pct": 80.0, "resets_at": _iso(-86400)}}
    assert menubar.usage_summary(codex, _NOW) == "Weekly ?"


def test_usage_summary_passed_from_the_reset_instant_on():
    at_reset = {"five_hour": {"pct": 53.0, "resets_at": _iso(0)}}
    assert menubar.usage_summary(at_reset, _NOW) == "5h ?"
    a_minute_left = {"five_hour": {"pct": 53.0, "resets_at": _iso(60)}}
    assert menubar.usage_summary(a_minute_left, _NOW) == "5h 53% (1m)"


def test_measured_zero_and_missing_window_are_not_a_passed_reset():
    usage = {"seven_day": {"pct": 0.0, "resets_at": _iso(6 * 86400)}}
    assert menubar.usage_summary(usage, _NOW) == "7d 0% (6d 0h)"
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="both")
    assert menubar.format_title("a@x.com", usage, s, _NOW) == "⇄ 0%"


def test_format_title_keeps_each_figure_in_place_past_a_reset():
    # The title tells 5h from 7d by position alone, so a window past its
    # reset leaves a placeholder instead of closing the gap.
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="both")
    five_passed = {
        "five_hour": {"pct": 19.0, "resets_at": _iso(-43 * 3600)},
        "seven_day": {"pct": 22.0, "resets_at": _iso(3 * 86400)},
    }
    assert menubar.format_title("a@x.com", five_passed, s, _NOW) == "⇄ ? · 22%"
    weekly_passed = {
        "five_hour": {"pct": 19.0, "resets_at": _iso(3600)},
        "seven_day": {"pct": 95.0, "resets_at": _iso(-86400)},
    }
    assert menubar.format_title("a@x.com", weekly_passed, s, _NOW) == "⇄ 19% · ?"


def test_format_title_scoped_past_its_reset():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="off", title_scoped=True)
    usage = {
        "five_hour": {"pct": 5.0},
        "scoped": [
            {"name": "Fable", "pct": 100.0, "resets_at": _iso(-86400)},
            {"name": "Opus", "pct": 7.0, "resets_at": _iso(86400)},
        ],
    }
    assert menubar.format_title("a@x.com", usage, s, _NOW) == "⇄ Fable ? · Opus 7%"


# --- run() app glue ------------------------------------------------------------

def test_run_without_the_extra_raises_clean_error(monkeypatch):
    """A missing menubar extra surfaces as ClaudeSwitchError, not a traceback.

    A ``None`` entry in ``sys.modules`` makes ``import AppKit`` raise.
    """
    monkeypatch.setitem(sys.modules, "AppKit", None)
    with pytest.raises(ClaudeSwitchError, match=r"ccswap\[menubar\]"):
        menubar.run(switcher=None)


@pytest.mark.skipif(sys.platform == "win32", reason="no SIGUSR1 on Windows")
def test_run_takes_restart_requests_before_the_engines_start(monkeypatch, tmp_path):
    """SIGUSR1 (from `ccswap upgrade`) is ignored from the first line, then
    becomes a restart request before any engine can be mid-switch. The marker
    tells the CLI this pid has the handler."""
    import signal
    from types import SimpleNamespace

    from ccswap import app_bundle, menubar_controller, menubar_popover
    from ccswap.launch_agent import RESTART_MARKER

    events = []
    marker = tmp_path / RESTART_MARKER
    app = SimpleNamespace(setActivationPolicy_=lambda policy: None)
    monkeypatch.setitem(sys.modules, "AppKit", SimpleNamespace(
        NSApplication=SimpleNamespace(sharedApplication=lambda: app),
        NSApplicationActivationPolicyAccessory=1,
    ))
    monkeypatch.setattr(menubar, "_importable", lambda module: True)
    monkeypatch.setattr(menubar, "pick_shell", lambda *a: "popover")
    monkeypatch.setattr(app_bundle, "maybe_reexec", lambda backup: events.append("reexec"))
    monkeypatch.setattr(app_bundle, "in_bundle", lambda: True)
    monkeypatch.setattr(menubar, "framework_build_warning", lambda: None)
    monkeypatch.setattr(menubar, "acquire_single_instance", lambda backup: None)
    monkeypatch.setattr(menubar.signal, "signal", lambda sig, handler: events.append((sig, handler)))

    class Controller:
        def __init__(self, *a, **k):
            pass

        def start(self):
            events.append(("start", marker.read_text()))

        def stop(self):
            pass

        def request_restart(self):
            events.append("restart")

    monkeypatch.setattr(menubar_controller, "MenuBarController", Controller)
    monkeypatch.setattr(menubar_popover, "run", lambda controller: 0)

    assert menubar.run(SimpleNamespace(backup_dir=tmp_path)) == 0
    assert events[:2] == [(signal.SIGUSR1, signal.SIG_IGN), "reexec"]
    handler = events[2]
    assert handler[0] == signal.SIGUSR1 and callable(handler[1])
    assert events[3] == ("start", str(os.getpid()))
    handler[1](signal.SIGUSR1, None)
    assert events[-1] == "restart"
    assert not marker.exists()  # dropped when run() returns; Quit paths may skip this


@pytest.mark.parametrize(
    "style, classic, webkit, rumps, expected",
    [
        ("popover", False, True, True, "popover"),
        ("popover", True, True, True, "classic"),  # --classic wins for one run
        ("classic", False, True, True, "classic"),
        ("popover", False, False, True, "classic"),  # no WebKit: fall back
        ("popover", False, False, False, None),
        ("classic", False, True, False, None),
    ],
)
def test_pick_shell(style, classic, webkit, rumps, expected):
    assert menubar.pick_shell(style, classic, webkit, rumps) == expected


class TestFrameworkBuildWarning:
    """The menu bar draws nothing from a framework build on macOS 26.

    See #310. The interpreter *version* is not the variable — measured with the
    same bare rumps app, Homebrew 3.14.6 and 3.10.21 (both framework) draw
    nothing while uv-managed 3.14.7 and 3.13.15 (neither framework) draw.
    Nothing here can fix that; these tests are about the warning, not the icon.
    """

    def test_silent_on_a_build_that_draws(self):
        assert menubar.framework_build_warning("", "uv", "26.6.2") is None

    def test_silent_on_macos_where_framework_builds_still_draw(self):
        # The evidence is a framework build *on macOS 26*. Warning on 14 or 15
        # would nag every Homebrew user on every launch, and in the service log
        # on every restart, about something that works there.
        assert menubar.framework_build_warning("Python", "uv", "15.7") is None
        assert menubar.framework_build_warning("Python", "uv", "14.2") is None

    def test_warns_from_macos_26_onwards(self):
        assert menubar.framework_build_warning("Python", "uv", "26.0") is not None
        assert menubar.framework_build_warning("Python", "uv", "27.1") is not None

    def test_unreadable_macos_version_stays_quiet(self):
        assert menubar.framework_build_warning("Python", "uv", "") is None

    def test_the_wording_does_not_overclaim(self):
        # An observation on one machine that has also been seen to behave
        # otherwise; "observed" is what the evidence supports.
        msg = menubar.framework_build_warning("Python", "uv", "26.6.2")
        assert "observed" in msg

    def test_warns_on_a_framework_build(self):
        assert menubar.framework_build_warning("Python", "uv", "26.6.2") is not None

    def test_the_version_is_not_the_gate(self):
        # A framework build warns whatever the version; a non-framework one
        # never does. Keying on version_info was the original mistake here.
        assert menubar.framework_build_warning("Python", None, "26.6.2") is not None
        assert menubar.framework_build_warning("", None, "26.6.2") is None

    def test_uv_gets_a_uv_remedy(self):
        msg = menubar.framework_build_warning("Python", "uv", "26.6.2")
        assert "--managed-python" in msg

    def test_pipx_is_not_handed_a_uv_command(self):
        # `uv tool install --force` would overwrite pipx's own executable.
        msg = menubar.framework_build_warning("Python", "pipx", "26.6.2")
        assert "uv tool install" not in msg
        assert "pipx install" in msg

    def test_unknown_install_method_still_says_what_to_aim_for(self):
        msg = menubar.framework_build_warning("Python", None, "26.6.2")
        assert "non-framework" in msg

    def test_the_warning_names_the_silence(self):
        # The symptom is that everything looks healthy, so say so.
        msg = menubar.framework_build_warning("Python", "uv", "26.6.2")
        assert "logs nothing" in msg


# --- engine errors must not vanish -------------------------------------------
#
# The hosted auto-switch engine reports a failed tick as an ErrorEvent. The
# menu bar dropped those: nothing in the log, nothing on screen. Field case —
# every tick's switch raised "Current account credential is empty" for two
# days while the icon sat there looking healthy.


def test_engine_error_is_surfaced_the_first_time():
    ev = ErrorEvent(message="Current account credential is empty")
    assert should_surface_engine_error(ev, {}, now=1000.0) is True


def test_engine_error_repeating_every_tick_is_not_a_notification_storm():
    ev = ErrorEvent(message="Current account credential is empty")
    seen: dict = {}
    assert should_surface_engine_error(ev, seen, now=1000.0) is True
    assert should_surface_engine_error(ev, seen, now=1060.0) is False


def test_engine_error_resurfaces_after_the_quiet_period():
    ev = ErrorEvent(message="Current account credential is empty")
    seen: dict = {}
    should_surface_engine_error(ev, seen, now=1000.0)
    assert should_surface_engine_error(ev, seen, now=1000.0 + ENGINE_ERROR_REPEAT_S) is True


def test_two_alternating_engine_errors_are_each_limited():
    a = ErrorEvent(message="Current account credential is empty")
    b = ErrorEvent(message="Claude config file not found")
    seen: dict = {}
    surfaced = [
        should_surface_engine_error(ev, seen, now=1000.0 + 60 * i)
        for i, ev in enumerate([a, b, a, b, a, b])
    ]
    assert surfaced == [True, True, False, False, False, False]


def test_engine_errors_differing_only_in_numbers_are_one_error():
    seen: dict = {}
    first = ErrorEvent(message="LockError: lock held by pid 4242 for 31s")
    later = ErrorEvent(message="LockError: lock held by pid 4243 for 92s")
    assert should_surface_engine_error(first, seen, now=1000.0) is True
    assert should_surface_engine_error(later, seen, now=1060.0) is False


def test_engine_error_table_is_pruned():
    seen: dict = {}
    for i in range(50):
        should_surface_engine_error(
            ErrorEvent(message=f"error kind {chr(65 + i % 26)}{i}"), seen, now=0.0
        )
    should_surface_engine_error(ErrorEvent(message="x"), seen, now=ENGINE_ERROR_REPEAT_S)
    assert list(seen) == ["x"]



# --- sentinel rows: the state, not the remedy ---------------------------------


def test_menu_note_keeps_the_state_and_drops_the_remedy():
    from ccswap.switcher import USAGE_RELOGIN_REQUIRED

    note = menubar.SENTINEL_NOTES[USAGE_RELOGIN_REQUIRED]
    assert "cswap add" in note, "premise: the note carries a remedy"
    assert menubar.menu_note(note) == "re-login needed"


def test_every_sentinel_note_fits_a_menu_row():
    # A menu is as wide as its widest row; one expired account must not
    # double it (the 614pt row #171 measured against 314pt for the others).
    for note in menubar.SENTINEL_NOTES.values():
        short = menubar.menu_note(note)
        assert " — " not in short
        assert len(short) <= menubar.MENU_NOTE_LIMIT


def test_menu_note_truncates_an_unknown_long_state_with_an_ellipsis():
    short = menubar.menu_note("x" * 60)
    assert short.endswith("…")
    assert len(short) == menubar.MENU_NOTE_LIMIT


def test_menu_note_leaves_a_short_note_alone():
    assert menubar.menu_note("API key (no quota)") == "API key (no quota)"
    assert menubar.usage_summary("no credentials") == "no credentials"


def test_account_row_shows_the_sentinel_state_not_the_remedy():
    from ccswap.switcher import USAGE_RELOGIN_REQUIRED

    label = menubar.format_account_label(
        2, "b@x.com", menubar.SENTINEL_NOTES[USAGE_RELOGIN_REQUIRED]
    )
    assert label.endswith("re-login needed")
    assert "cswap add" not in label


def test_set_tooltip_reaches_the_native_item_and_tolerates_its_absence():
    class _NSMenuItem:
        tip = None

        def setToolTip_(self, text):
            self.tip = text

    class _Item:
        def __init__(self):
            self._menuitem = _NSMenuItem()

    item = _Item()
    menubar._set_tooltip(item, "re-login needed — the full remedy")
    assert item._menuitem.tip == "re-login needed — the full remedy"
    menubar._set_tooltip(object(), "ignored")  # no native item behind it: no error


# --- health row: auto-switch state + refresh age -------------------------------


def test_health_label_off():
    label, attention = menubar.health_label(
        auto_enabled=False, engine_running=False, usage_age=90, refresh_interval=60
    )
    assert label == "Auto-switch off · usage read 1m ago"
    assert attention is False


def test_health_label_running():
    label, attention = menubar.health_label(
        auto_enabled=True, engine_running=True, usage_age=30, refresh_interval=60
    )
    assert label == "Auto-switch running · usage read just now"
    assert attention is False


def test_health_label_enabled_but_not_running_needs_attention():
    # The state that used to look healthy: the toggle on, no engine behind it.
    label, attention = menubar.health_label(
        auto_enabled=True, engine_running=False, usage_age=30, refresh_interval=60
    )
    assert label.startswith("⚠ Auto-switch stopped, click to restart")
    assert attention is True


def test_health_label_dates_a_stale_reading_and_a_missing_one():
    label, _ = menubar.health_label(
        auto_enabled=False, engine_running=False, usage_age=2 * 3600, refresh_interval=60
    )
    assert "usage stale, read 2h 0m ago" in label
    label, _ = menubar.health_label(
        auto_enabled=False, engine_running=False, usage_age=None, refresh_interval=60
    )
    assert label.endswith("no usage reading yet")


def test_health_label_stale_threshold_has_a_floor():
    # Three 30 s display intervals is not stale while the engine polls the
    # active account every few minutes; the floor is fifteen minutes.
    label, _ = menubar.health_label(
        auto_enabled=True, engine_running=True, usage_age=600, refresh_interval=30
    )
    assert "stale" not in label
    label, _ = menubar.health_label(
        auto_enabled=True, engine_running=True, usage_age=16 * 60, refresh_interval=30
    )
    assert "stale" in label
    # With a long interval the multiple wins: 3 x 600 s = 30 min.
    label, _ = menubar.health_label(
        auto_enabled=True, engine_running=True, usage_age=20 * 60, refresh_interval=600
    )
    assert "stale" not in label


def _row(num, is_active, fetched_at):
    return (num, f"a{num}@x.com", is_active, {}, {}, None, False, fetched_at)


def test_active_usage_age_dates_the_active_accounts_reading_not_the_snapshot():
    # A store-only refresh is new; the reading it serves can be hours old.
    snapshot = {"accounts": [_row(1, False, 1000.0), _row(2, True, 1000.0 - 2.5 * 3600)]}
    assert menubar.active_usage_age(snapshot, now=1000.0) == 2.5 * 3600


def test_active_usage_age_is_none_without_an_active_reading():
    assert menubar.active_usage_age({"accounts": [_row(1, False, 10.0)]}, now=20.0) is None
    assert menubar.active_usage_age({"accounts": [_row(1, True, None)]}, now=20.0) is None
    assert menubar.active_usage_age(dict(menubar.EMPTY_SNAPSHOT), now=20.0) is None


@pytest.mark.parametrize(
    "seconds, text",
    [(5, "just now"), (120, "2m ago"), (3900, "1h 5m ago"), (90000, "1d 1h ago")],
)
def test_age_text(seconds, text):
    assert menubar._age_text(seconds) == text


def test_engine_exit_applies_only_to_the_hosted_engine():
    old, new = object(), object()
    assert menubar.engine_exit_applies(old, old) is True
    # Restart race: the predecessor's thread finishes after the replacement
    # started; its exit must not clear the replacement.
    assert menubar.engine_exit_applies(new, old) is False
    # Already let go through the app's own stop.
    assert menubar.engine_exit_applies(None, old) is False


def test_engine_stopped_event_names_the_error_or_the_plain_end():
    engine = object()
    assert menubar.EngineStoppedEvent(engine, "RuntimeError: boom").human() == "RuntimeError: boom"
    assert menubar.EngineStoppedEvent(engine).human() == "the engine loop ended on its own"
    assert menubar.EngineStoppedEvent.kind == "engine-stopped"


def test_format_title_attention_prefix():
    settings = menubar.MenuBarSettings()
    assert menubar.format_title(None, None, settings, attention=True) == "⚠ ⇄"
    assert menubar.format_title("loc@papaya.asia", _USAGE, settings, attention=True).startswith("⚠ ⇄ ")
    assert not menubar.format_title("loc@papaya.asia", _USAGE, settings).startswith("⚠")


def test_clearing_every_menubar_key_does_not_reimport_the_old_file(tmp_path: Path):
    from ccswap import settings

    (tmp_path / "menubar_settings.json").write_text(json.dumps({"auto_switch_enabled": True, "title_pct": "5h"}))
    assert menubar.MenuBarSettings.load(tmp_path).auto_switch_enabled is True  # imported once
    settings.set_setting(tmp_path, "menubar.autoSwitch", "false")
    settings.unset_setting(tmp_path, "menubar.titlePct")
    settings.unset_setting(tmp_path, "menubar.autoSwitch")
    s = menubar.MenuBarSettings.load(tmp_path)
    assert s.auto_switch_enabled is False and s.title_pct == "both"


def test_corrupt_settings_json_does_not_fall_back_to_the_old_file(tmp_path: Path):
    (tmp_path / "menubar_settings.json").write_text(json.dumps({"auto_switch_enabled": True}))
    (tmp_path / "settings.json").write_text("{ broken", encoding="utf-8")
    assert menubar.MenuBarSettings.load(tmp_path) == menubar.MenuBarSettings()
    assert (tmp_path / "settings.json").read_text() == "{ broken"  # never overwritten


def test_antigravity_weekly_title_rolls_after_its_reset():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="7d")
    past = {"scoped": [{"name": "G · weekly", "window": "weekly", "pct": 80.0,
                        "resets_at": "2020-01-01T00:00:00+00:00"}]}
    assert "80%" not in menubar.format_title("a@x.io", past, s)


def test_empty_settings_json_still_imports_the_old_file(tmp_path: Path):
    (tmp_path / "menubar_settings.json").write_text(json.dumps({"auto_switch_enabled": True}))
    (tmp_path / "settings.json").write_text("{}", encoding="utf-8")
    assert menubar.MenuBarSettings.load(tmp_path).auto_switch_enabled is True


def test_scoped_title_lists_extras_only_next_to_account_wide_windows():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="both", title_scoped=True)
    # Antigravity: groups only -> just the 5h and weekly maxima, no group list
    assert menubar.format_title("a@x.io", _AGY_USAGE, s, now=0, icon=False) == "30% · 40%"
    # Claude: account-wide windows plus a per-model extra -> the extra is named
    claude = {"five_hour": {"pct": 10.0}, "seven_day": {"pct": 69.0},
              "scoped": [{"name": "Fable", "pct": 0.0}]}
    assert menubar.format_title("a@x.io", claude, s, now=0, icon=False) == "10% · 69% · Fable 0%"


def test_a_cli_menubar_key_imports_the_old_file_first(tmp_path: Path):
    from ccswap import settings

    (tmp_path / "menubar_settings.json").write_text(json.dumps({"auto_switch_enabled": True, "title_pct": "5h"}))
    settings.set_setting(tmp_path, "menubar.refreshInterval", "30")  # before the menu bar ever ran
    s = menubar.MenuBarSettings.load(tmp_path)
    assert s.auto_switch_enabled is True and s.title_pct == "5h" and s.refresh_interval == 30
