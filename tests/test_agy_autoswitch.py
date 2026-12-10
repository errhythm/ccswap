"""Tests for quota-based switching of the shared Antigravity login."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from ccswap.agy import SWITCH_NOTE
from ccswap.agy_autoswitch import AgyAutoSwitchEngine, gemini_windows
from ccswap.autoswitch import TickOutcome
from ccswap.models import AccountSnapshot, AccountsSnapshot
from ccswap.settings import AutoSwitchSettings, load_settings
from ccswap.usage_store import UsageEntry, UsageRecovery

NOW = 1_000_000.0
UNUSED = "1970-01-01T00:00:00Z"


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")


def _window(group: str, window: str, pct: float, resets_at: str) -> dict:
    return {"name": f"{group} · {window}", "group": group, "bucket_id": f"{group}-{window}",
            "bucket_name": f"{window} limit remaining", "window": window,
            "pct": pct, "resets_at": resets_at}


def _usage(weekly: float, five_hour: float = 0.0, *, weekly_reset: float = NOW + 86_400,
           five_hour_reset: float = NOW + 3_600, other: float | None = None) -> dict:
    other_reset = UNUSED if other is None else _iso(NOW + 3_600)
    return {"scoped": [
        _window("Gemini Models", "weekly", weekly, _iso(weekly_reset)),
        _window("Gemini Models", "5h", five_hour, _iso(five_hour_reset)),
        _window("Claude and GPT models", "weekly", other or 0, other_reset),
        _window("Claude and GPT models", "5h", other or 0, other_reset),
    ]}


def _account(number: str, usage: dict | None, *, active: bool = False,
             switchable: bool = True, age_s: float | None = 5.0,
             last_error: str | None = None,
             recovery: UsageRecovery | None = None) -> AccountSnapshot:
    return AccountSnapshot(
        number=number, email=f"{number}@example.com", org_name="Antigravity", org_uuid="",
        is_active=active, kind="oauth", switchable=switchable,
        usage=UsageEntry(last_good=usage, age_s=age_s, last_error=last_error, recovery=recovery),
    )


class FakeAgySwitcher:
    def __init__(self, tmp_path: Path, accounts: tuple[AccountSnapshot, ...]) -> None:
        self.backup_dir = tmp_path
        self.accounts = accounts
        self.switched_to: list[str] = []

    def accounts_snapshot(self, fetch: set[str] | None = None) -> AccountsSnapshot:
        active = next((a.number for a in self.accounts if a.is_active), None)
        return AccountsSnapshot(active, self.accounts, taken_at=0)

    def switch_to(self, number: str, *, json_output: bool) -> dict:
        self.switched_to.append(number)
        source = next(account for account in self.accounts if account.is_active)
        target = next(account for account in self.accounts if account.number == number)
        return {"switched": True,
                "from": {"number": int(source.number), "email": source.email},
                "to": {"number": int(target.number), "email": target.email}}


def _engine(switcher, events, **settings) -> AgyAutoSwitchEngine:
    return AgyAutoSwitchEngine(
        switcher, AutoSwitchSettings(**settings), events.append, clock=lambda: NOW
    )


def test_gemini_windows_ignore_other_groups_and_unused_resets():
    usage = _usage(80, 30, other=100)
    usage["scoped"][1]["resets_at"] = UNUSED
    assert gemini_windows(usage, NOW) == [
        ("Weekly", 80, _iso(NOW + 86_400)),
        ("5h", 0.0, UNUSED),
    ]
    assert gemini_windows(None, NOW) == []
    assert gemini_windows({"scoped": "bad"}, NOW) == []


def test_gemini_windows_ignore_other_gemini_groups():
    usage = _usage(10, 5)
    usage["scoped"].append(_window("Gemini 4 Argon", "weekly", 100, _iso(NOW + 3_600)))
    assert gemini_windows(usage, NOW) == [
        ("Weekly", 10, _iso(NOW + 86_400)),
        ("5h", 5, _iso(NOW + 3_600)),
    ]


def test_switches_off_an_exhausted_weekly_window_and_records_state(tmp_path):
    switcher = FakeAgySwitcher(tmp_path, (
        _account("1", _usage(99.8, 12), active=True), _account("2", _usage(1, 1)),
    ))
    events = []
    engine = _engine(switcher, events, strategy="consume-first")

    assert engine.tick() is TickOutcome.SWITCHED
    assert switcher.switched_to == ["2"]
    assert events[0].windows["1"] == {"Weekly": 99.8, "5h": 12}
    assert events[-1].trigger == "proactive"
    assert events[-1].warnings == [SWITCH_NOTE]
    state = json.loads((tmp_path / "agy_autoswitch_state.json").read_text())
    assert state["lastSwitchTo"] == "2"
    assert not (tmp_path / "codex_autoswitch_state.json").exists()


def test_five_hour_window_binds_when_it_is_worse(tmp_path):
    switcher = FakeAgySwitcher(tmp_path, (
        _account("1", _usage(20, 95), active=True), _account("2", _usage(10, 0)),
    ))
    events = []
    assert _engine(switcher, events).tick() is TickOutcome.SWITCHED
    assert events[0].headroom["1"] == 5


def test_claude_and_gpt_group_does_not_trigger_a_switch(tmp_path):
    switcher = FakeAgySwitcher(tmp_path, (
        _account("1", _usage(20, 10, other=100), active=True), _account("2", _usage(0)),
    ))
    events = []
    assert _engine(switcher, events).tick() is TickOutcome.NO_ACTION
    assert events[-1].reason == "below-threshold"
    assert events[-1].detail == "20% < 90%"


def test_passed_reset_reads_as_unused(tmp_path):
    stale = _usage(100, 100, weekly_reset=NOW - 1, five_hour_reset=NOW - 1)
    switcher = FakeAgySwitcher(tmp_path, (
        _account("1", _usage(100, 50), active=True), _account("2", stale),
    ))
    events = []
    assert _engine(switcher, events).tick() is TickOutcome.SWITCHED
    assert switcher.switched_to == ["2"]
    assert events[0].headroom["2"] == 100


def test_missing_gemini_group_is_unknown_usage(tmp_path):
    usage = {"scoped": [_window("Claude and GPT models", "weekly", 100, _iso(NOW + 60))]}
    switcher = FakeAgySwitcher(tmp_path, (
        _account("1", usage, active=True), _account("2", _usage(0)),
    ))
    events = []
    assert _engine(switcher, events).tick() is TickOutcome.NO_ACTION
    assert events[-1].reason == "active-usage-unknown"
    assert not switcher.switched_to


def test_frozen_readings_are_not_acted_on(tmp_path):
    error = "Antigravity CLI is not installed"
    for active_age, candidate_age, reason in ((None, 5, "active-usage-unknown"),
                                              (601, 5, "active-usage-unknown"),
                                              (5, 601, "no-qualifying-candidate")):
        switcher = FakeAgySwitcher(tmp_path, (
            _account("1", _usage(100), active=True, age_s=active_age, last_error=error),
            _account("2", _usage(0), age_s=candidate_age, last_error=error),
        ))
        events = []
        _engine(switcher, events).tick()
        assert not switcher.switched_to
        assert events[-1].reason == reason
    assert events[0].fetch_errors == {"2": error}


def test_consume_first_moves_to_the_sooner_weekly_reset_below_threshold(tmp_path):
    switcher = FakeAgySwitcher(tmp_path, (
        _account("1", _usage(20, weekly_reset=NOW + 5 * 86_400), active=True),
        _account("2", _usage(60, weekly_reset=NOW + 86_400)),
    ))
    events = []
    assert _engine(switcher, events, strategy="consume-first").tick() is TickOutcome.SWITCHED
    assert events[-1].trigger == "consume-first"


def test_all_past_threshold_stays_until_the_active_account_is_exhausted(tmp_path):
    def accounts(active_pct):
        return (_account("1", _usage(active_pct), active=True), _account("2", _usage(95)))

    events = []
    switcher = FakeAgySwitcher(tmp_path, accounts(97))
    assert _engine(switcher, events, strategy="consume-first").tick() is TickOutcome.BLOCKED
    assert events[-1].reason == "no-qualifying-candidate"
    assert not switcher.switched_to

    switcher = FakeAgySwitcher(tmp_path, accounts(100))
    assert _engine(switcher, events, strategy="consume-first").tick() is TickOutcome.SWITCHED
    assert switcher.switched_to == ["2"]
    assert events[-1].trigger == "at-limit"


def test_every_account_exhausted_reports_all_exhausted(tmp_path):
    switcher = FakeAgySwitcher(tmp_path, (
        _account("1", _usage(100), active=True), _account("2", _usage(30, 100)),
    ))
    events = []
    assert _engine(switcher, events).tick() is TickOutcome.BLOCKED
    assert events[-1].kind == "all-exhausted"


def test_recovery_pending_candidate_is_never_a_target(tmp_path):
    switcher = FakeAgySwitcher(tmp_path, (
        _account("1", _usage(100), active=True),
        _account("2", _usage(0), switchable=False),
    ))
    events = []
    assert _engine(switcher, events).tick() is TickOutcome.BLOCKED
    assert events[-1].reason == "no-candidates"
    assert not switcher.switched_to


def test_weekly_gate_applies_to_the_gemini_weekly_window(tmp_path):
    switcher = FakeAgySwitcher(tmp_path, (
        _account("1", _usage(80), active=True), _account("2", _usage(10)),
    ))
    events = []
    assert _engine(switcher, events, threshold_7d=75).tick() is TickOutcome.SWITCHED
    assert events[-1].trigger == "proactive"


def test_no_managed_login_names_the_agy_add_step(tmp_path):
    switcher = FakeAgySwitcher(tmp_path, (_account("1", _usage(0)),))
    events = []
    assert _engine(switcher, events).tick() is TickOutcome.NO_ACTION
    assert events[-1].reason == "no-active-account"
    assert "ccswap agy add" in events[-1].detail


def _conflict(number: str) -> UsageRecovery:
    return UsageRecovery("refresh-conflict", f"/backup/agy/refresh-conflict-{number}-1.json")


def _recovery_alerts(events) -> list:
    return [event for event in events if event.kind == "agy-recovery-required"]


def test_account_needing_recovery_alerts_with_the_add_step(tmp_path):
    switcher = FakeAgySwitcher(tmp_path, (
        _account("1", _usage(10), active=True),
        _account("2", None, switchable=False, recovery=_conflict("2")),
    ))
    events = []
    _engine(switcher, events).tick()
    [alert] = _recovery_alerts(events)
    assert "2@example.com" in alert.human()
    assert "ccswap agy add" in alert.human()
    assert alert.to_json()["account"] == {"number": 2, "email": "2@example.com"}


def test_recovery_alerts_without_an_active_managed_login(tmp_path):
    switcher = FakeAgySwitcher(tmp_path, (
        _account("1", None, switchable=False, recovery=_conflict("1")),
    ))
    events = []
    assert _engine(switcher, events).tick() is TickOutcome.NO_ACTION
    [alert] = _recovery_alerts(events)
    assert "1@example.com" in alert.human()


def test_pending_save_retry_does_not_alert(tmp_path):
    switcher = FakeAgySwitcher(tmp_path, (
        _account("1", _usage(10), active=True),
        _account("2", None, switchable=False,
                 recovery=UsageRecovery("refresh-persistence", "/backup/agy/tmp-2")),
    ))
    events = []
    _engine(switcher, events).tick()
    assert _recovery_alerts(events) == []


def test_recovery_alert_is_sent_per_account_and_hourly(tmp_path):
    from ccswap.notify import EventNotifier
    from ccswap.settings import NOTIFY_DEFAULT_EVENTS, NotifySettings

    switcher = FakeAgySwitcher(tmp_path, (
        _account("1", None, switchable=False, recovery=_conflict("1")),
        _account("2", None, switchable=False, recovery=_conflict("2")),
    ))
    calls = []
    clock = {"now": 0.0}
    notifier = EventNotifier(
        NotifySettings(command="notify-me", events=NOTIFY_DEFAULT_EVENTS), "agy",
        clock=lambda: clock["now"],
        runner=lambda command, payload, env: calls.append(env) or 0,
        background=False,
    )
    engine = _engine(switcher, [])
    engine._notifier = notifier
    engine.tick()
    clock["now"] = 59 * 60
    engine.tick()
    assert [env["CCSWAP_EVENT"] for env in calls] == ["agy-recovery-required"] * 2
    assert calls[0]["CCSWAP_TITLE"] == "Antigravity: Login needs recovery"
    clock["now"] = 61 * 60
    engine.tick()
    assert len(calls) == 4


def test_antigravity_setting_is_opt_in_and_strict(tmp_path):
    assert AutoSwitchSettings().antigravity is False
    (tmp_path / "settings.json").write_text('{"autoswitch":{"antigravity":true}}')
    assert load_settings(tmp_path).antigravity is True
    (tmp_path / "settings.json").write_text('{"autoswitch":{"antigravity":1}}')
    assert load_settings(tmp_path).antigravity is False
