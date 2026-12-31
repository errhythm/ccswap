"""Tests for quota-based switching of saved Codex accounts."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ccswap.agy_autoswitch import AgyAutoSwitchEngine
from ccswap.autoswitch import ErrorEvent, SwitchEvent, TickOutcome
from ccswap.codex_autoswitch import CodexAutoSwitchEngine
from ccswap.models import AccountSnapshot, AccountsSnapshot
from ccswap.quota_display import QuotaDirection, QuotaDisplay, QuotaLabels
from ccswap.settings import AutoSwitchSettings
from ccswap.usage_store import STALE_OK_S, UsageEntry


def _account(number: str, pct: float, *, active: bool = False) -> AccountSnapshot:
    return AccountSnapshot(
        number=number,
        email=f"{number}@example.com",
        org_name="Codex",
        org_uuid=number,
        is_active=active,
        kind="oauth",
        switchable=True,
        usage=UsageEntry(last_good={"five_hour": {"pct": pct}}, age_s=0.0),
    )


class FakeCodexSwitcher:
    def __init__(self, tmp_path: Path, accounts: tuple[AccountSnapshot, ...]) -> None:
        self.backup_dir = tmp_path
        self.codex_home = tmp_path / "codex-home"
        self.accounts = accounts
        self.switched_to: list[str] = []
        self.reload_daemon: list[bool] = []
        self.fetches: list[set[str] | None] = []

    def accounts_snapshot(self, fetch: set[str] | None = None) -> AccountsSnapshot:
        self.fetches.append(fetch)
        active = next((a.number for a in self.accounts if a.is_active), None)
        return AccountsSnapshot(active, self.accounts, taken_at=0)

    def switch_to(self, number: str, *, json_output: bool, reload_daemon: bool = True) -> dict:
        self.switched_to.append(number)
        self.reload_daemon.append(reload_daemon)
        source = next(account for account in self.accounts if account.is_active)
        target = next(account for account in self.accounts if account.number == number)
        return {
            "switched": True,
            "from": {"number": int(source.number), "email": source.email},
            "to": {"number": int(target.number), "email": target.email},
        }


def test_switches_to_the_healthiest_candidate_and_records_restart_warning(
    tmp_path, monkeypatch
):
    monkeypatch.setattr("ccswap.codex.is_codex_running", lambda: True)
    switcher = FakeCodexSwitcher(
        tmp_path, (_account("1", 95, active=True), _account("2", 20))
    )
    events = []
    engine = CodexAutoSwitchEngine(
        switcher, AutoSwitchSettings(), events.append, clock=lambda: 1_000
    )

    outcome = engine.tick()

    assert outcome is TickOutcome.SWITCHED
    assert switcher.fetches == [None]
    assert switcher.switched_to == ["2"]
    switch = events[-1]
    assert switch.kind == "switch"
    assert len(switch.warnings) == 1
    assert "Codex is running" in switch.warnings[0]


@pytest.mark.parametrize("running,hint", [
    (False, "next time you start Codex"),
    (None, "Couldn't tell whether Codex is running"),
])
def test_records_next_launch_warning_when_codex_is_not_running(tmp_path, monkeypatch, running, hint):
    monkeypatch.setattr("ccswap.codex.is_codex_running", lambda: running)
    switcher = FakeCodexSwitcher(
        tmp_path, (_account("1", 95, active=True), _account("2", 20))
    )
    events = []
    engine = CodexAutoSwitchEngine(
        switcher, AutoSwitchSettings(), events.append, clock=lambda: 1_000
    )

    outcome = engine.tick()

    assert outcome is TickOutcome.SWITCHED
    switch = events[-1]
    assert len(switch.warnings) == 1
    assert hint in switch.warnings[0]


def test_does_not_switch_while_active_account_is_below_threshold(tmp_path):
    switcher = FakeCodexSwitcher(
        tmp_path, (_account("1", 75, active=True), _account("2", 10))
    )
    events = []
    engine = CodexAutoSwitchEngine(
        switcher, AutoSwitchSettings(), events.append, clock=lambda: 1_000
    )

    outcome = engine.tick()

    assert outcome is TickOutcome.NO_ACTION
    assert switcher.switched_to == []
    assert events[-1].kind == "no-switch"
    assert events[-1].reason == "below-threshold"


def test_dry_run_reports_a_switch_without_changing_the_active_account(tmp_path):
    switcher = FakeCodexSwitcher(
        tmp_path, (_account("1", 100, active=True), _account("2", 20))
    )
    events = []
    engine = CodexAutoSwitchEngine(
        switcher,
        AutoSwitchSettings(),
        events.append,
        dry_run=True,
        clock=lambda: 1_000,
    )

    outcome = engine.tick()

    assert outcome is TickOutcome.SWITCHED
    assert switcher.switched_to == []
    assert events[-1].kind == "switch"
    assert events[-1].dry_run


def test_session_candidate_is_not_switchable(tmp_path):
    from dataclasses import replace

    switcher = FakeCodexSwitcher(tmp_path, (
        _account('1', 100, active=True), replace(_account('2', 10), switchable=False),
    ))
    events = []
    engine = CodexAutoSwitchEngine(switcher, AutoSwitchSettings(), events.append)
    assert engine.tick() is TickOutcome.BLOCKED
    assert switcher.switched_to == []
    assert events[-1].reason == 'no-candidates'


def test_final_custody_rejection_is_not_retried(tmp_path, monkeypatch):
    from ccswap.exceptions import SwitchError

    switcher = FakeCodexSwitcher(tmp_path, (
        _account('1', 100, active=True), _account('2', 10), _account('3', 20),
    ))
    calls = []

    def refuse(number, **_):
        calls.append(number)
        raise SwitchError('session live')

    monkeypatch.setattr(switcher, 'switch_to', refuse)
    events = []
    engine = CodexAutoSwitchEngine(switcher, AutoSwitchSettings(), events.append)
    assert engine.tick() is TickOutcome.ERROR
    assert calls == ['2']
    assert events[-1].kind == 'error'
    assert not engine.state_path.exists()


def _weekly_account(number, pct, reset, *, active=False, weekly_pct=20):
    account = _account(number, pct, active=active)
    resets_at = (
        datetime.fromtimestamp(reset, timezone.utc).isoformat()
        if reset is not None else None
    )
    return replace(
        account,
        usage=UsageEntry(last_good={
            "five_hour": {"pct": pct},
            "weekly": {"pct": weekly_pct, "resets_at": resets_at},
        }, age_s=0.0),
    )


def test_per_window_gates_trigger_and_keep_absolute_poll_headroom(tmp_path, monkeypatch):
    monkeypatch.setattr("ccswap.codex.is_codex_running", lambda: False)
    for window in ("5h", "7d"):
        switcher = FakeCodexSwitcher(tmp_path, (
            _weekly_account("1", 75 if window == "5h" else 20, 3000,
                            active=True, weekly_pct=75 if window == "7d" else 20),
            _weekly_account("2", 10, 2000, weekly_pct=10),
        ))
        settings = AutoSwitchSettings(threshold=90, **{
            "threshold_5h" if window == "5h" else "threshold_7d": 75,
        })
        events = []
        engine = CodexAutoSwitchEngine(
            switcher, settings, events.append, dry_run=True, clock=lambda: 1000
        )
        assert engine.tick() is TickOutcome.SWITCHED
        assert events[0].headroom["1"] == 25
        assert events[-1].trigger == "proactive"


def test_proactive_candidate_must_clear_each_gate(tmp_path):
    for window in ("5h", "7d"):
        switcher = FakeCodexSwitcher(tmp_path, (
            _weekly_account("1", 95, 3000, active=True),
            _weekly_account("2", 71 if window == "5h" else 10, 2000,
                            weekly_pct=71 if window == "7d" else 10),
        ))
        settings = AutoSwitchSettings(threshold=90, **{
            "threshold_5h" if window == "5h" else "threshold_7d": 70,
        })
        events = []
        engine = CodexAutoSwitchEngine(
            switcher, settings, events.append, clock=lambda: 1000
        )
        assert engine.tick() is TickOutcome.BLOCKED
        assert not switcher.switched_to


def test_consume_first_below_threshold_switches_even_with_less_headroom(tmp_path, monkeypatch):
    monkeypatch.setattr("ccswap.codex.is_codex_running", lambda: False)
    switcher = FakeCodexSwitcher(tmp_path, (
        _weekly_account("1", 20, 3000, active=True),
        _weekly_account("2", 60, 2000),
    ))
    events = []
    engine = CodexAutoSwitchEngine(
        switcher, AutoSwitchSettings(strategy="consume-first"),
        events.append, clock=lambda: 1000,
    )
    assert engine.tick() is TickOutcome.SWITCHED
    assert switcher.switched_to == ["2"]
    assert events[-1].trigger == "consume-first"


def test_consume_first_below_threshold_holds_without_eligible_candidate(tmp_path):
    cases = (
        (2000, 3000, 20, 20),  # active resets first
        (2000, 2000, 20, 20),  # strictly sooner is required
        (None, 2000, 20, 20),
        (900, 2000, 20, 20),  # past active reset is unknown
        (3000, None, 20, 20),
        (3000, 900, 20, 20),  # past candidate reset is unknown
        (3000, 1000, 20, 20),  # reset must be in the future
        (3000, 2000, 100, 20),  # exhausted candidate
        (3000, 2000, 20, 70),  # candidate at its Weekly gate
        (3000, 2000, 70, 20),  # candidate at its 5h gate
    )
    for active_reset, candidate_reset, pct, weekly_pct in cases:
        switcher = FakeCodexSwitcher(tmp_path, (
            _weekly_account("1", 20, active_reset, active=True),
            _weekly_account("2", pct, candidate_reset, weekly_pct=weekly_pct),
        ))
        events = []
        engine = CodexAutoSwitchEngine(
            switcher, AutoSwitchSettings(strategy="consume-first",
                                         threshold_5h=70, threshold_7d=70),
            events.append, clock=lambda: 1000,
        )
        assert engine.tick() is TickOutcome.NO_ACTION
        assert not switcher.switched_to
        assert events[-1].reason == "below-threshold"


def test_consume_first_without_candidates_is_not_blocked(tmp_path):
    switcher = FakeCodexSwitcher(tmp_path, (
        _weekly_account("1", 20, 3000, active=True),
    ))
    events = []
    engine = CodexAutoSwitchEngine(
        switcher, AutoSwitchSettings(strategy="consume-first"),
        events.append, clock=lambda: 1000,
    )
    assert engine.tick() is TickOutcome.NO_ACTION
    assert events[-1].reason == "below-threshold"


def test_consume_first_obeys_cooldown(tmp_path):
    switcher = FakeCodexSwitcher(tmp_path, (
        _weekly_account("1", 20, 3000, active=True),
        _weekly_account("2", 30, 2000),
    ))
    events = []
    engine = CodexAutoSwitchEngine(
        switcher, AutoSwitchSettings(strategy="consume-first"),
        events.append, clock=lambda: 1000,
    )
    engine.state_path.write_text(json.dumps({"lastSwitchAt": 999}))
    assert engine.tick() is TickOutcome.NO_ACTION
    assert not switcher.switched_to
    assert events[-1].reason == "cooldown"


def test_consume_first_ranks_future_weekly_resets_before_headroom(tmp_path, monkeypatch):
    monkeypatch.setattr("ccswap.codex.is_codex_running", lambda: False)
    for active_pct in (95, 100):
        for unknown_reset in (None, 900):
            switcher = FakeCodexSwitcher(tmp_path, (
                _weekly_account("1", active_pct, 4000, active=True),
                _weekly_account("2", 10, unknown_reset),
                _weekly_account("3", 30, 3000),
                _weekly_account("4", 60, 2000),
            ))
            events = []
            engine = CodexAutoSwitchEngine(
                switcher, AutoSwitchSettings(strategy="consume-first"),
                events.append, dry_run=True, clock=lambda: 1000,
            )
            assert engine.tick() is TickOutcome.SWITCHED
            assert events[-1].to_ref["number"] == 4
            assert not switcher.switched_to


def test_consume_first_dry_run_does_not_write_state(tmp_path, monkeypatch):
    monkeypatch.setattr("ccswap.codex.is_codex_running", lambda: False)
    switcher = FakeCodexSwitcher(tmp_path, (
        _weekly_account("1", 20, 3000, active=True),
        _weekly_account("2", 30, 2000),
    ))
    events = []
    engine = CodexAutoSwitchEngine(
        switcher, AutoSwitchSettings(strategy="consume-first"),
        events.append, dry_run=True, clock=lambda: 1000,
    )
    assert engine.tick() is TickOutcome.SWITCHED
    assert events[-1].trigger == "consume-first"
    assert events[-1].dry_run
    assert not switcher.switched_to
    assert not engine.state_path.exists()


def test_consume_first_rechecks_cooldown_under_lock(tmp_path, monkeypatch):
    switcher = FakeCodexSwitcher(tmp_path, (
        _weekly_account("1", 20, 3000, active=True),
        _weekly_account("2", 30, 2000),
    ))
    events = []
    engine = CodexAutoSwitchEngine(
        switcher, AutoSwitchSettings(strategy="consume-first"),
        events.append, clock=lambda: 1000,
    )
    states = iter(({}, {"lastSwitchAt": 999}))
    monkeypatch.setattr(engine, "_read_state", lambda: next(states))
    assert engine.tick() is TickOutcome.NO_ACTION
    assert not switcher.switched_to
    assert events[-1].reason == "cooldown"


def test_consume_first_unknown_resets_fall_back_to_headroom(tmp_path, monkeypatch):
    monkeypatch.setattr("ccswap.codex.is_codex_running", lambda: False)
    switcher = FakeCodexSwitcher(tmp_path, (
        _weekly_account("1", 100, 3000, active=True),
        _weekly_account("2", 60, None),
        _weekly_account("3", 10, 900),
    ))
    events = []
    engine = CodexAutoSwitchEngine(
        switcher, AutoSwitchSettings(strategy="consume-first"),
        events.append, dry_run=True, clock=lambda: 1000,
    )
    assert engine.tick() is TickOutcome.SWITCHED
    assert events[-1].to_ref["number"] == 3


def test_below_threshold_detail_reports_the_tightest_gate(tmp_path):
    for strategy in ("best", "consume-first"):
        for five_hour, weekly, expected in (
            (70, 80, "Weekly 80% < 85%"),
            (86, 80, "5h 86% < 90%"),
            (85, 80, "5h 85% < 90%"),  # equal slack: higher usage binds
        ):
            switcher = FakeCodexSwitcher(tmp_path, (
                _weekly_account("1", five_hour, 3000, active=True, weekly_pct=weekly),
            ))
            events = []
            engine = CodexAutoSwitchEngine(
                switcher,
                AutoSwitchSettings(strategy=strategy, threshold=90, threshold_7d=85),
                events.append, clock=lambda: 1000,
            )
            assert engine.tick() is TickOutcome.NO_ACTION
            assert events[-1].reason == "below-threshold"
            assert events[-1].detail == expected


def test_below_threshold_detail_without_overrides_keeps_historical_text(tmp_path):
    switcher = FakeCodexSwitcher(tmp_path, (_account("1", 75.4, active=True),))
    events = []
    engine = CodexAutoSwitchEngine(
        switcher, AutoSwitchSettings(threshold=90), events.append, clock=lambda: 1000,
    )
    assert engine.tick() is TickOutcome.NO_ACTION
    assert events[-1].detail == "75% < 90%"
    assert "24.6% left, switch at 10% left" in events[-1].human(QuotaDisplay(QuotaDirection.REMAINING))
    assert "75.4% used, switch at 90% used" in events[-1].human(QuotaDisplay(labels=QuotaLabels.BOTH))
    assert "24.6%, switch at 10%" in events[-1].human(QuotaDisplay(QuotaDirection.REMAINING, QuotaLabels.NONE))


def test_best_ranks_candidates_by_distance_to_their_gates(tmp_path, monkeypatch):
    monkeypatch.setattr("ccswap.codex.is_codex_running", lambda: False)
    switcher = FakeCodexSwitcher(tmp_path, (
        _weekly_account("1", 95, 3000, active=True),
        _weekly_account("2", 10, 2000, weekly_pct=40),
        _weekly_account("3", 50, 2000, weekly_pct=0),
    ))
    events = []
    engine = CodexAutoSwitchEngine(
        switcher, AutoSwitchSettings(threshold=90, threshold_7d=50, hysteresis_pct=10),
        events.append, dry_run=True, clock=lambda: 1000,
    )
    assert engine.tick() is TickOutcome.SWITCHED
    assert events[-1].to_ref["number"] == 3
    # Polls continue reporting real quota headroom, not policy-adjusted values.
    assert events[0].headroom["2"] == 60
    assert events[0].headroom["3"] == 50


def test_stop_before_run_loop_is_not_lost(tmp_path):
    switcher = FakeCodexSwitcher(tmp_path, (_account("1", 10, active=True),))
    engine = CodexAutoSwitchEngine(
        switcher, AutoSwitchSettings(), lambda e: None, clock=lambda: 1_000
    )
    engine.stop()
    assert engine.run_loop() == 0  # returns at once instead of ticking forever
    assert switcher.fetches == []


@pytest.mark.parametrize("engine_cls, provider", [
    (CodexAutoSwitchEngine, "codex"),
    (AgyAutoSwitchEngine, "agy"),
])
def test_engine_notifies_with_its_provider(tmp_path, engine_cls, provider):
    from ccswap.settings import set_setting

    set_setting(tmp_path, "notify.command", "true")
    # Antigravity keeps its accounts in <root>/agy; settings.json is in <root>.
    backup_dir = tmp_path / "agy" if provider == "agy" else tmp_path
    backup_dir.mkdir(exist_ok=True)
    switcher = FakeCodexSwitcher(backup_dir, (_account("1", 95, active=True),))
    engine = engine_cls(switcher, AutoSwitchSettings(), lambda _e: None)
    sent: list = []
    engine._notifier._runner = lambda cmd, payload, env: sent.append(
        (env["CCSWAP_PROVIDER"], json.loads(payload)["provider"])
    ) or 0
    engine._notifier._background = False
    engine._emit(ErrorEvent(message="boom"))
    assert sent == [(provider, provider)]
    assert engine_cls(switcher, AutoSwitchSettings(), lambda _e: None, dry_run=True)._notifier is None


def _standby(account: AccountSnapshot) -> AccountSnapshot:
    return replace(account, standby=True)


def _tick(tmp_path, accounts, monkeypatch, **settings):
    monkeypatch.setattr("ccswap.codex.is_codex_running", lambda: False)
    switcher = FakeCodexSwitcher(tmp_path, accounts)
    events = []
    engine = CodexAutoSwitchEngine(
        switcher, AutoSwitchSettings(**settings), events.append, clock=lambda: 1000
    )
    return engine.tick(), switcher, events


def test_standby_loses_to_a_regular_account_that_has_more_room(tmp_path, monkeypatch):
    outcome, switcher, _ = _tick(tmp_path, (
        _account("1", 95, active=True), _account("2", 60), _standby(_account("3", 5)),
    ), monkeypatch)
    assert outcome is TickOutcome.SWITCHED
    assert switcher.switched_to == ["2"]


def test_standby_loses_under_consume_first_even_when_it_resets_sooner(tmp_path, monkeypatch):
    outcome, switcher, _ = _tick(tmp_path, (
        _weekly_account("1", 95, 4000, active=True),
        _weekly_account("2", 60, 3000),
        _standby(_weekly_account("3", 5, 2000)),
    ), monkeypatch, strategy="consume-first")
    assert outcome is TickOutcome.SWITCHED
    assert switcher.switched_to == ["2"]


def test_standby_is_chosen_when_every_regular_account_is_over_its_line(tmp_path, monkeypatch):
    for strategy in ("best", "consume-first"):
        (tmp_path / strategy).mkdir()  # own state file, so no cooldown carries over
        outcome, switcher, _ = _tick(tmp_path / strategy, (
            _weekly_account("1", 95, 4000, active=True),
            _weekly_account("2", 95, 3000),
            _standby(_weekly_account("3", 20, 5000)),
        ), monkeypatch, strategy=strategy)
        assert outcome is TickOutcome.SWITCHED
        assert switcher.switched_to == ["3"]


def test_regular_account_with_room_beats_standby_at_the_limit_escape(tmp_path, monkeypatch):
    # A regular account over its line but with room still outranks a healthier standby.
    outcome, switcher, _ = _tick(tmp_path, (
        _account("1", 100, active=True), _account("2", 96), _standby(_account("3", 30)),
    ), monkeypatch)
    assert outcome is TickOutcome.SWITCHED
    assert switcher.switched_to == ["2"]


# (active, 2, 3) as (pct, weekly reset) at clock 1000, and main's pick per strategy.
_NO_STANDBY_CASES = {
    "at-limit": (((100, 4000), (96, 2000), (30, 5000)), {"best": "3", "consume-first": "2"}),
    "proactive": (((96, 4000), (60, 3000), (20, 5000)), {"best": "3", "consume-first": "2"}),
    "below-line": (((50, 4000), (40, 2000), (10, 5000)), {"best": None, "consume-first": "2"}),
}


@pytest.mark.parametrize("strategy", ["best", "consume-first"])
@pytest.mark.parametrize("case", sorted(_NO_STANDBY_CASES))
def test_no_standby_flags_pick_exactly_what_main_picks(tmp_path, monkeypatch, case, strategy):
    from tests.test_agy_autoswitch import FakeAgySwitcher, NOW, _account as agy_account, _usage, _engine

    rows, picks = _NO_STANDBY_CASES[case]
    expected = [picks[strategy]] if picks[strategy] else []
    _, switcher, _ = _tick(tmp_path, tuple(
        _weekly_account(str(n), pct, reset, active=n == 1) for n, (pct, reset) in enumerate(rows, 1)
    ), monkeypatch, strategy=strategy)
    assert switcher.switched_to == expected
    agy = FakeAgySwitcher(tmp_path / "agy", tuple(
        agy_account(str(n), _usage(pct, weekly_reset=NOW + reset), active=n == 1)
        for n, (pct, reset) in enumerate(rows, 1)
    ))
    _engine(agy, [], strategy=strategy).tick()
    assert agy.switched_to == expected


def test_consume_first_never_nudges_a_healthy_regular_account_onto_standby(tmp_path, monkeypatch):
    outcome, switcher, events = _tick(tmp_path, (
        _weekly_account("1", 20, 4000, active=True),
        _standby(_weekly_account("2", 5, 2000)),
    ), monkeypatch, strategy="consume-first")
    assert outcome is not TickOutcome.SWITCHED
    assert not switcher.switched_to


def test_active_standby_is_not_pushed_back_while_below_its_line(tmp_path, monkeypatch):
    outcome, switcher, _ = _tick(tmp_path, (
        _standby(_account("1", 50, active=True)), _account("2", 5),
    ), monkeypatch)
    assert outcome is TickOutcome.NO_ACTION
    assert not switcher.switched_to


def test_agy_engine_shares_the_standby_ordering(tmp_path):
    from tests.test_agy_autoswitch import FakeAgySwitcher, _account as agy_account, _usage, _engine

    switcher = FakeAgySwitcher(tmp_path, (
        agy_account("1", _usage(99.8, 12), active=True),
        replace(agy_account("2", _usage(1, 1)), standby=True),
        agy_account("3", _usage(60, 1)),
    ))
    assert _engine(switcher, [], strategy="best").tick() is TickOutcome.SWITCHED
    assert switcher.switched_to == ["3"]


def _exhausted(number: str, resets: dict[str, str | None], *, active: bool = False) -> AccountSnapshot:
    windows = {key: {"pct": 100.0, "resets_at": at} for key, at in resets.items()}
    return replace(_account(number, 100, active=active), usage=UsageEntry(last_good=windows, age_s=0.0))


@pytest.mark.parametrize("second,expected", [
    # Account 2 waits for its later window; account 1's single window is sooner.
    ({"five_hour": "2026-01-01T01:00:00Z", "seven_day": "2026-01-03T00:00:00Z"}, "2026-01-02T00:00:00Z"),
    ({"five_hour": "2026-01-01T01:00:00Z"}, "2026-01-01T01:00:00Z"),
    ({"five_hour": None}, None),  # an exhausted window with no reset time
])
def test_all_exhausted_reports_the_earliest_recovery(tmp_path, second, expected):
    now = datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()
    switcher = FakeCodexSwitcher(tmp_path, (
        _exhausted("1", {"five_hour": "2026-01-02T00:00:00Z"}, active=True),
        _exhausted("2", second),
    ))
    events = []
    engine = CodexAutoSwitchEngine(switcher, AutoSwitchSettings(), events.append, clock=lambda: now)

    assert engine.tick() is TickOutcome.BLOCKED
    assert events[-1].kind == "all-exhausted"
    assert events[-1].earliest_reset_at == expected


@pytest.mark.parametrize("codex_threshold, outcome", [
    (None, TickOutcome.NO_ACTION),  # threshold7d 98: 85% weekly is fine
    (80, TickOutcome.SWITCHED),
])
def test_codex_threshold_gates_codex_weekly_on_its_own(
    tmp_path, monkeypatch, codex_threshold, outcome
):
    monkeypatch.setattr("ccswap.codex.is_codex_running", lambda: False)
    switcher = FakeCodexSwitcher(tmp_path, (
        _weekly_account("1", 10, 3000, active=True, weekly_pct=85),
        _weekly_account("2", 10, 2000, weekly_pct=10),
    ))
    settings = AutoSwitchSettings(
        threshold=90, threshold_7d=98, codex_threshold=codex_threshold
    )
    engine = CodexAutoSwitchEngine(
        switcher, settings, lambda e: None, dry_run=True, clock=lambda: 1000
    )
    assert engine.tick() is outcome


def test_codex_threshold_leaves_antigravity_on_threshold7d():
    from ccswap.codex_autoswitch import _codex_gates

    settings = AutoSwitchSettings(threshold_7d=98, codex_threshold=80)
    assert _codex_gates(settings, "codex")["weekly"] == 80
    assert _codex_gates(settings, "agy")["weekly"] == 98


def _with_balance(account: AccountSnapshot, balance) -> AccountSnapshot:
    usage = dict(account.usage.last_good or {})
    if balance is not None:
        usage["credits"] = {"has_credits": True, "balance": balance}
    return replace(account, usage=UsageEntry(last_good=usage, age_s=0.0))


def _credit_events(tmp_path, monkeypatch, balances_per_tick, *,
                   provider_cls=CodexAutoSwitchEngine, dry_runs=None, emails=None,
                   workspaces=None):
    """Tick once per balance list; return each tick's credits-spent events."""
    monkeypatch.setattr("ccswap.codex.is_codex_running", lambda: False)
    ticks = []
    for tick, balances in enumerate(balances_per_tick):
        accounts = []
        for n, balance in enumerate(balances, start=1):
            account = _with_balance(_account(str(n), 10, active=n == 1), balance)
            if emails is not None:
                account = replace(account, email=emails[tick])
            if workspaces is not None:
                account = replace(account, org_uuid=workspaces[tick])
            accounts.append(account)
        switcher = FakeCodexSwitcher(tmp_path, tuple(accounts))
        events = []
        # A fresh engine each tick: the baseline must survive a restart.
        provider_cls(switcher, AutoSwitchSettings(), events.append, clock=lambda: 1_000,
                     dry_run=bool(dry_runs and dry_runs[tick])).tick()
        ticks.append([e for e in events if e.kind == "codex-credits-spent"])
    return ticks


def test_credit_balance_drop_alerts_once_per_drop_and_survives_restart(tmp_path, monkeypatch):
    ticks = _credit_events(tmp_path, monkeypatch, [[500.0], [500.0], [497.5], [497.5]])
    assert [len(t) for t in ticks] == [0, 0, 1, 0]
    event = ticks[2][0]
    assert event.account == {"number": 1, "email": "1@example.com"}
    assert (event.previous, event.balance) == (500.0, 497.5)
    assert event.dedup_key == "1|1@example.com"
    assert "spent 2.50 credits" in event.human()
    assert event.to_json()["event"] == "codex-credits-spent"


def test_credit_top_up_resets_baseline_silently_and_missing_reading_keeps_it(
    tmp_path, monkeypatch
):
    ticks = _credit_events(
        tmp_path, monkeypatch, [[100.0], [1000.0], [None], [990.0]]
    )
    assert [len(t) for t in ticks] == [0, 0, 0, 1]
    assert (ticks[3][0].previous, ticks[3][0].balance) == (1000.0, 990.0)


def test_credit_baseline_is_tracked_per_account(tmp_path, monkeypatch):
    ticks = _credit_events(tmp_path, monkeypatch, [[50.0, 80.0], [50.0, 70.0]])
    assert [e.account["number"] for e in ticks[1]] == [2]
    state = json.loads((tmp_path / "codex_autoswitch_state.json").read_text())
    assert state["creditBalances"] == {"1|1@example.com|1": 50.0, "2|2@example.com|2": 70.0}


def test_dry_run_reports_a_drop_but_leaves_the_baseline_for_the_real_engine(
    tmp_path, monkeypatch
):
    ticks = _credit_events(
        tmp_path, monkeypatch, [[100.0], [90.0], [90.0]], dry_runs=[False, True, False]
    )
    # The dry run prints the drop; the real engine after it still alerts.
    assert [len(t) for t in ticks] == [0, 1, 1]
    state = json.loads((tmp_path / "codex_autoswitch_state.json").read_text())
    assert state["creditBalances"] == {"1|1@example.com|1": 90.0}


def test_same_email_in_another_workspace_starts_a_fresh_baseline(tmp_path, monkeypatch):
    ticks = _credit_events(
        tmp_path, monkeypatch, [[500.0], [20.0]], workspaces=["ws-a", "ws-b"]
    )
    assert ticks == [[], []]


def test_reused_slot_starts_a_fresh_baseline(tmp_path, monkeypatch):
    ticks = _credit_events(
        tmp_path, monkeypatch, [[500.0], [20.0]], emails=["old@example.com", "new@example.com"]
    )
    assert ticks == [[], []]


def test_antigravity_does_not_watch_codex_credits(tmp_path, monkeypatch):
    class Engine(AgyAutoSwitchEngine):
        def _settings_root(self):
            return self.switcher.backup_dir

    ticks = _credit_events(tmp_path, monkeypatch, [[50.0], [10.0]], provider_cls=Engine)
    assert ticks == [[], []]


def _aged(account: AccountSnapshot, age_s: float, error: str | None = "HTTP 401") -> AccountSnapshot:
    """The entry a failed fetch leaves behind: the last good numbers, ageing."""
    return replace(account, usage=replace(account.usage, age_s=age_s, last_error=error))


def _run_tick(tmp_path, *accounts, **settings):
    switcher = FakeCodexSwitcher(tmp_path, accounts)
    events = []
    outcome = CodexAutoSwitchEngine(
        switcher, AutoSwitchSettings(**settings), events.append, clock=lambda: 1_000
    ).tick()
    return outcome, switcher.switched_to, events


def _resetting(number: str, pct: float, resets_at: float, *, active: bool = False):
    stamp = datetime.fromtimestamp(resets_at, tz=timezone.utc).isoformat()
    return replace(_account(number, pct, active=active), usage=UsageEntry(
        last_good={"weekly": {"pct": pct, "resets_at": stamp}}, age_s=0.0,
    ))


@pytest.mark.parametrize("active_pct", [95, 100])
def test_never_switches_onto_a_candidate_whose_reading_went_stale(
    tmp_path, monkeypatch, active_pct
):
    monkeypatch.setattr("ccswap.codex.is_codex_running", lambda: False)
    outcome, switched_to, events = _run_tick(
        tmp_path, _account("1", active_pct, active=True), _aged(_account("2", 5), STALE_OK_S + 1),
    )

    assert outcome is TickOutcome.BLOCKED
    assert switched_to == []
    assert events[-1].reason == "no-qualifying-candidate"
    poll = next(event for event in events if event.kind == "poll")
    assert poll.headroom["2"] is None
    assert poll.fetch_errors == {"2": "HTTP 401"}


def test_prefers_a_current_reading_over_a_roomier_stale_one(tmp_path, monkeypatch):
    monkeypatch.setattr("ccswap.codex.is_codex_running", lambda: False)
    outcome, switched_to, _ = _run_tick(
        tmp_path, _account("1", 95, active=True),
        _aged(_account("2", 5), STALE_OK_S + 1), _account("3", 40),
    )

    assert outcome is TickOutcome.SWITCHED
    assert switched_to == ["3"]


def test_one_failed_check_keeps_a_recent_reading_usable(tmp_path, monkeypatch):
    monkeypatch.setattr("ccswap.codex.is_codex_running", lambda: False)
    outcome, switched_to, _ = _run_tick(
        tmp_path, _account("1", 95, active=True), _aged(_account("2", 5), STALE_OK_S),
    )

    assert outcome is TickOutcome.SWITCHED
    assert switched_to == ["2"]


@pytest.mark.parametrize("strategy", ["best", "consume-first"])
def test_stale_active_reading_below_the_line_is_unknown(tmp_path, strategy):
    outcome, switched_to, events = _run_tick(
        tmp_path, _aged(_resetting("1", 40, 9_000, active=True), STALE_OK_S + 1),
        _resetting("2", 10, 5_000), strategy=strategy,
    )

    assert outcome is TickOutcome.NO_ACTION
    assert switched_to == []
    assert events[-1].reason == "active-usage-unknown"


@pytest.mark.parametrize("resets_at,expected", [(9_000, ["2"]), (999, [])])
def test_stale_active_reading_over_the_line_counts_until_its_window_resets(
    tmp_path, monkeypatch, resets_at, expected
):
    monkeypatch.setattr("ccswap.codex.is_codex_running", lambda: False)
    _, switched_to, _ = _run_tick(
        tmp_path, _aged(_resetting("1", 97, resets_at, active=True), STALE_OK_S + 1),
        _account("2", 10),
    )

    assert switched_to == expected


@pytest.mark.parametrize("five_hour,weekly,trigger", [
    ((10, 999), (100, 9_000), "at-limit"),   # only the 5h window has reset
    ((0, None), (100, 9_000), "at-limit"),   # an idle 5h window can lack a reset time
    ((100, 999), (95, 9_000), "proactive"),  # the full 5h window has reset, weekly is at 95%
    ((100, 999), (20, 9_000), None),         # the only window at its line has reset
    ((100, None), (20, 9_000), None),        # no telling whether it has
])
def test_stale_active_windows_each_count_until_their_own_reset(
    tmp_path, monkeypatch, five_hour, weekly, trigger
):
    monkeypatch.setattr("ccswap.codex.is_codex_running", lambda: False)
    active = replace(_account("1", 0, active=True), usage=UsageEntry(last_good={
        key: {"pct": pct, "resets_at": resets_at and datetime.fromtimestamp(
            resets_at, tz=timezone.utc).isoformat()}
        for key, (pct, resets_at) in {"five_hour": five_hour, "weekly": weekly}.items()
    }))
    _, switched_to, events = _run_tick(
        tmp_path, _aged(active, STALE_OK_S + 1), _account("2", 10),
    )

    assert switched_to == (["2"] if trigger else [])
    assert [event.trigger for event in events if event.kind == "switch"] == (
        [trigger] if trigger else []
    )


@pytest.mark.parametrize("engine_cls", [CodexAutoSwitchEngine, AgyAutoSwitchEngine])
def test_a_stopped_engine_reads_nothing(tmp_path, engine_cls):
    switcher = FakeCodexSwitcher(tmp_path, (_account("1", 95, active=True), _account("2", 20)))
    events = []
    engine = engine_cls(switcher, AutoSwitchSettings(), events.append, clock=lambda: 1_000)
    engine.stop()

    assert engine.tick() is TickOutcome.NO_ACTION
    assert switcher.fetches == []
    assert [e.reason for e in events] == ["engine-stopped"]


def test_a_stop_during_the_usage_read_blocks_the_switch(tmp_path):
    switcher = FakeCodexSwitcher(tmp_path, (_account("1", 95, active=True), _account("2", 20)))
    events = []
    engine = CodexAutoSwitchEngine(
        switcher, AutoSwitchSettings(), events.append, clock=lambda: 1_000
    )
    real = switcher.accounts_snapshot

    def read_then_stop(fetch=None):
        engine.stop()
        return real(fetch)

    switcher.accounts_snapshot = read_then_stop
    assert engine.tick() is TickOutcome.NO_ACTION
    assert switcher.switched_to == []
    assert events[-1].reason == "engine-stopped"


# --- a background server that still holds the previous account ----------------


def _on_previous(monkeypatch, number="2"):
    monkeypatch.setattr("ccswap.codex_autoswitch.server_login",
                        lambda state, home: (number, f"{number}@example.com"))


def _tick_with(tmp_path, accounts, **settings):
    switcher = FakeCodexSwitcher(tmp_path, accounts)
    events = []
    engine = CodexAutoSwitchEngine(
        switcher, AutoSwitchSettings(**settings), events.append, clock=lambda: 1_000)
    return engine.tick(), switcher, events, engine


def test_warns_when_codex_runs_out_on_the_previous_account(tmp_path, monkeypatch):
    _on_previous(monkeypatch)
    outcome, switcher, events, _ = _tick_with(
        tmp_path, (_account("1", 23, active=True), _account("2", 97)))
    assert outcome is TickOutcome.BLOCKED
    assert switcher.switched_to == []
    event = events[-1]
    assert event.kind == "codex-restart-needed"
    assert event.account["number"] == 2 and event.selected["number"] == 1
    assert "still using Account-2" in event.human()
    assert "quit Codex, then run 'ccswap codex resume'" in event.human()
    assert event.to_json()["usedPct"] == 97


@pytest.mark.parametrize("weekly,kind", [(81, "codex-restart-needed"), (70, "no-switch")])
def test_previous_account_shows_its_real_usage_under_a_codex_threshold(
    tmp_path, monkeypatch, weekly, kind,
):
    _on_previous(monkeypatch)
    _, _, events, _ = _tick_with(
        tmp_path, (_week("1", 5, WEEK - 7200, active=True), _week("2", weekly, WEEK - 7200)),
        threshold=95.0, codex_threshold=80.0)
    assert events[-1].kind == kind
    assert f"{weekly}%" in events[-1].human()


def test_reports_the_previous_account_while_it_has_room(tmp_path, monkeypatch):
    _on_previous(monkeypatch)
    outcome, switcher, events, _ = _tick_with(
        tmp_path, (_account("1", 0, active=True), _account("2", 40)))
    assert outcome is TickOutcome.NO_ACTION
    assert events[-1].reason == "codex-not-restarted"
    assert "Account-2, 40%" in events[-1].detail


def test_still_leaves_a_spent_selected_account(tmp_path, monkeypatch):
    _on_previous(monkeypatch)
    outcome, switcher, _, _ = _tick_with(
        tmp_path, (_account("1", 97, active=True), _account("2", 97), _account("3", 5)))
    assert outcome is TickOutcome.SWITCHED
    assert switcher.switched_to == ["3"]


@pytest.mark.parametrize("login", [("1", "1@example.com"), ("2", "replaced@example.com"),
                                   ("9", "9@example.com")])
def test_ignores_a_server_login_that_changes_nothing(tmp_path, monkeypatch, login):
    monkeypatch.setattr("ccswap.codex_autoswitch.server_login", lambda state, home: login)
    _, _, events, _ = _tick_with(
        tmp_path, (_account("1", 23, active=True), _account("2", 97)))
    assert events[-1].reason == "below-threshold"


def test_switch_line_carries_its_warnings(tmp_path):
    _, _, events, _ = _tick_with(tmp_path, (_account("1", 95, active=True), _account("2", 20)))
    assert events[-1].human().startswith("Switched Account-1 -> Account-2")
    assert events[-1].warnings[0].rstrip(".") in events[-1].human()


def test_switch_line_joins_several_warnings():
    event = SwitchEvent(trigger="proactive", from_ref=None, to_ref=None,
                        warnings=["First thing.", "Second thing"])
    assert event.human().endswith("(proactive). First thing. Second thing")


def test_accounts_in_use_near_the_line_are_read_sooner(tmp_path, monkeypatch):
    _on_previous(monkeypatch)
    _, _, _, engine = _tick_with(
        tmp_path, (_account("1", 20, active=True), _account("2", 85), _account("3", 85)),
        threshold=95.0)
    assert engine._urgent == {"2"}  # not 3, which nothing is spending
    seen = []
    snapshot = engine.switcher.accounts_snapshot
    engine.switcher.accounts_snapshot = (
        lambda fetch=None, *, urgent=frozenset(): seen.append(urgent) or snapshot(fetch))
    engine.tick()
    assert seen == [{"2"}]


def _week(number, pct, resets_in, *, active=False, at=1_000):
    reset = datetime.fromtimestamp(at + resets_in, timezone.utc).isoformat()
    base = _account(number, pct, active=active)
    return replace(base, usage=UsageEntry(
        last_good={"weekly": {"pct": pct, "resets_at": reset}}, fetched_at=at, age_s=0.0))


WEEK = 7 * 24 * 3600


@pytest.mark.parametrize("active,other,moves", [
    ((0, WEEK), (0, WEEK - 30), False),       # both unstarted: seconds apart mean nothing
    ((10, WEEK - 7200), (0, WEEK - 30), False),
    ((0, WEEK - 30), (10, WEEK - 7200), True),  # the started one is the one running out
    ((0, WEEK - 7200), (0, WEEK - 9000), True),  # started, though still at 0%
])
def test_consume_first_ignores_unstarted_weekly_windows(tmp_path, active, other, moves):
    _, switcher, _, engine = _tick_with(
        tmp_path, (_week("1", *active, active=True), _week("2", *other)),
        strategy="consume-first")
    engine.tick()  # the same reading again confirms nothing
    assert switcher.switched_to == []
    switcher.accounts = (_week("1", *active, active=True, at=1_200), _week("2", *other, at=1_200))
    engine.tick()
    assert switcher.switched_to == (["2"] if moves else [])


def test_consume_first_ignores_one_odd_reading_of_an_unused_window(tmp_path):
    """A started window at 0% can briefly read as not started."""
    pinned = (_week("1", 0, WEEK - 9000, active=True), _week("2", 0, WEEK - 7200))
    _, switcher, _, engine = _tick_with(tmp_path, pinned, strategy="consume-first")
    for at, resets_in in ((1_200, WEEK), (1_400, WEEK - 9000), (1_600, WEEK), (1_800, WEEK - 9000)):
        switcher.accounts = (_week("1", 0, resets_in, active=True, at=at),
                             _week("2", 0, WEEK - 7200, at=at))
        engine.tick()
    assert switcher.switched_to == []
