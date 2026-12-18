"""Tests for cross-provider burn settings, state, evaluator, cached readers, and coordinator."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from ccswap.autoswitch import TickOutcome
from ccswap.burn import (
    evaluate_burn,
    read_cached_agy_snapshot,
    read_cached_claude_snapshot,
    read_cached_codex_snapshot,
)
from ccswap.burn_runner import (
    BurnCoordinator,
    BurnSwitchEvent,
    SnapshotHub,
    run_burn_once,
    unpolled_burn_providers,
)
from ccswap.burn_state import (
    BurnState,
    burn_state_path,
    load_burn_state,
    save_burn_state,
)
from ccswap.exceptions import ConfigError, LockError
from ccswap.models import AccountSnapshot, AccountsSnapshot
from ccswap.notify import EventNotifier
from ccswap.settings import (
    AutoSwitchSettings,
    BurnPeer,
    BurnSettings,
    NotifySettings,
    effective_settings,
    load_burn_settings,
    parse_burn_option,
    save_burn_peers,
    set_setting,
    settings_path,
    unrecognized_keys,
    validate_burn_peer_dict,
)
from ccswap.usage_store import FetchRecord, UsageEntry, UsageRecovery, UsageStore

NOW = 1_800_000_000.0


def _iso_in(hours: float, now: float = NOW) -> str:
    return datetime.fromtimestamp(now + hours * 3600.0, tz=timezone.utc).isoformat()


def _peers() -> tuple[BurnPeer, ...]:
    return (
        BurnPeer(
            id="neon",
            provider="agy",
            instance_id="antigravity",
            model="gemini-4-neon",
            options=(("thought_level", "high"),),
        ),
        BurnPeer(
            id="claude",
            provider="claude",
            instance_id="claudeAgent",
            model="claude-opus-5-5",
        ),
        BurnPeer(
            id="codex",
            provider="codex",
            instance_id="codex",
            model="gpt-6.3-astra",
            options=(("reasoningEffort", "high"),),
        ),
    )


def _claude_acc(
    number: str = "1",
    email: str = "c@example.com",
    *,
    pct_7d: float = 42.0,
    hours_left: float = 94.0,
    pct_5h: float = 10.0,
    disabled: bool = False,
    standby: bool = False,
    kind: str = "oauth",
    age_s: float = 30.0,
    rejected: dict | None = None,
    scoped: list[dict] | None = None,
) -> AccountSnapshot:
    usage: dict = {
        "five_hour": {"pct": pct_5h, "resets_at": _iso_in(3.0)},
        "seven_day": {"pct": pct_7d, "resets_at": _iso_in(hours_left)},
    }
    if rejected is not None:
        usage["rejected"] = rejected
    if scoped is not None:
        usage["scoped"] = scoped
    return AccountSnapshot(
        number=number,
        email=email,
        org_name="personal",
        org_uuid="org-1",
        is_active=True,
        kind=kind,
        switchable=True,
        usage=UsageEntry(last_good=usage, fetched_at=NOW - age_s, age_s=age_s),
        disabled=disabled,
        standby=standby,
    )


def _codex_acc(
    number: str = "1",
    email: str = "x@example.com",
    *,
    pct_weekly: float = 1.0,
    hours_left: float = 114.0,
    pct_5h: float = 5.0,
    disabled: bool = False,
    standby: bool = False,
    switchable: bool = True,
    age_s: float = 30.0,
) -> AccountSnapshot:
    usage = {
        "five_hour": {"pct": pct_5h, "resets_at": _iso_in(4.0)},
        "weekly": {"pct": pct_weekly, "resets_at": _iso_in(hours_left)},
    }
    return AccountSnapshot(
        number=number,
        email=email,
        org_name="Pro",
        org_uuid="acct-1",
        is_active=True,
        kind="oauth",
        switchable=switchable,
        usage=UsageEntry(last_good=usage, fetched_at=NOW - age_s, age_s=age_s),
        disabled=disabled,
        standby=standby,
    )


def _agy_acc(
    number: str = "1",
    email: str = "a@example.com",
    *,
    pct_weekly: float = 53.0,
    hours_left: float = 24.0,
    pct_5h: float = 10.0,
    disabled: bool = False,
    standby: bool = False,
    age_s: float = 30.0,
    recovery: UsageRecovery | None = None,
) -> AccountSnapshot:
    usage = {
        "scoped": [
            {
                "name": "Gemini Models",
                "group": "Gemini Models",
                "window": "weekly",
                "bucket_id": "g-w",
                "bucket_name": "Gemini",
                "pct": pct_weekly,
                "resets_at": _iso_in(hours_left),
            },
            {
                "name": "Gemini Models",
                "group": "Gemini Models",
                "window": "5h",
                "bucket_id": "g-5",
                "bucket_name": "Gemini",
                "pct": pct_5h,
                "resets_at": _iso_in(4.0),
            },
        ]
    }
    return AccountSnapshot(
        number=number,
        email=email,
        org_name="Antigravity",
        org_uuid="",
        is_active=True,
        kind="oauth",
        switchable=(recovery is None),
        usage=UsageEntry(
            last_good=usage, fetched_at=NOW - age_s, age_s=age_s, recovery=recovery
        ),
        disabled=disabled,
        standby=standby,
    )


class TestBurnSettingsAndState:
    def test_defaults_and_effective_settings(self, tmp_path: Path):
        cfg = load_burn_settings(tmp_path)
        assert cfg == BurnSettings()
        assert cfg.enabled is False
        assert cfg.t3_sync is False
        assert cfg.peers == ()
        rows = {spec.dotted: val for spec, val, _ in effective_settings(tmp_path)}
        assert rows["burn.enabled"] is False
        assert rows["burn.minUnusedPct"] == 15.0

    def test_rejects_unlisted_providers_and_bad_options(self, tmp_path: Path, caplog):
        with pytest.raises(ConfigError, match="provider"):
            validate_burn_peer_dict(
                {"id": "grok", "provider": "grok", "instanceId": "grok", "model": "grok-4"}
            )
        with pytest.raises(ConfigError, match="value"):
            validate_burn_peer_dict(
                {
                    "id": "codex",
                    "provider": "codex",
                    "instanceId": "codex",
                    "model": "gpt-6.3-astra",
                    "options": [{"id": "reasoningEffort", "value": 123}],
                }
            )
        assert parse_burn_option("flag=true") == ("flag", True)
        assert parse_burn_option("reasoningEffort=high") == ("reasoningEffort", "high")

        # Lenient load skips bad entries and preserves valid peers.
        settings_path(tmp_path).write_text(
            json.dumps(
                {
                    "schemaVersion": 1,
                    "burn": {
                        "enabled": True,
                        "homePeer": "codex",
                        "peers": [
                            {"id": "grok", "provider": "grok", "instanceId": "grok", "model": "grok-4"},
                            _peers()[2].to_json(),
                        ],
                    },
                }
            ),
            encoding="utf-8",
        )
        with caplog.at_level(logging.WARNING, logger="ccswap"):
            loaded = load_burn_settings(tmp_path)
        assert [p.id for p in loaded.peers] == ["codex"]
        assert unrecognized_keys(tmp_path) == []

    def test_local_settings_overlay_and_save_peers(self, tmp_path: Path):
        save_burn_peers(tmp_path, _peers())
        set_setting(tmp_path, "burn.enabled", "true")
        (tmp_path / "settings.local.json").write_text(
            json.dumps({"burn": {"homePeer": "claude", "minUnusedPct": 25.0}}),
            encoding="utf-8",
        )
        loaded = load_burn_settings(tmp_path)
        assert loaded.enabled is True
        assert loaded.home_peer == "claude"
        assert loaded.min_unused_pct == 25.0
        assert len(loaded.peers) == 3

    def test_burn_state_round_trip_and_corrupt_degradation(self, tmp_path: Path):
        state = BurnState(
            active_peer="neon",
            switched_at=NOW,
            last_written_default={"instanceId": "antigravity", "model": "gemini-4-neon", "options": []},
            last_written_fallback_set=True,
            last_written_fallback=None,
            manual_override_until=NOW + 3600,
            manual_override_observed_set=True,
            manual_override_observed=None,
            last_diagnostic="paused",
        )
        save_burn_state(tmp_path, state)
        assert load_burn_state(tmp_path) == state

        burn_state_path(tmp_path).write_text("{corrupt", encoding="utf-8")
        assert load_burn_state(tmp_path) == BurnState()


class TestEvaluateBurn:
    def test_ae1_unlisted_model_never_selected(self):
        burn = BurnSettings(enabled=True, home_peer="codex", peers=_peers())
        snaps = {
            "agy": AccountsSnapshot("1", (_agy_acc(pct_weekly=80.0, hours_left=48.0),), NOW),
            "claude": AccountsSnapshot("1", (_claude_acc(pct_7d=75.0, hours_left=48.0),), NOW),
            "codex": AccountsSnapshot("1", (_codex_acc(pct_weekly=70.0, hours_left=48.0),), NOW),
            "grok": AccountsSnapshot("1", (_codex_acc(pct_weekly=5.0, hours_left=6.0),), NOW),
        }
        decision = evaluate_burn(burn, AutoSwitchSettings(), snaps, BurnState(), NOW)
        assert decision.primary is not None
        assert decision.primary.provider != "grok"
        assert all(ev.peer.provider != "grok" for ev in decision.evaluations)

    def test_ae2_live_screenshot_ratios_pick_neon_primary_codex_fallback(self):
        # Live screenshot ratios:
        # Antigravity: 47% left (53% used), 1d (24h) left -> projected unused ~38.17%, urgency ~38.17
        # Codex: 99% left (1% used), 4d 18h (114h) left -> projected unused ~96.9%, urgency ~20.40
        # Claude: 58% left (42% used), 3d 22h (94h) left -> projected unused ~4.65% (<15%, on pace)
        burn = BurnSettings(enabled=True, home_peer="codex", peers=_peers())
        snaps = {
            "agy": AccountsSnapshot(
                "2",
                (
                    _agy_acc("1", "m@example.com", pct_weekly=92.0, hours_left=24.0),
                    _agy_acc("2", "l@example.com", pct_weekly=53.0, hours_left=24.0),
                ),
                NOW,
            ),
            "claude": AccountsSnapshot("1", (_claude_acc(pct_7d=42.0, hours_left=94.0),), NOW),
            "codex": AccountsSnapshot("1", (_codex_acc(pct_weekly=1.0, hours_left=114.0),), NOW),
        }
        decision = evaluate_burn(burn, AutoSwitchSettings(), snaps, BurnState(), NOW)
        assert decision.status == "active"
        assert decision.primary is not None and decision.primary.id == "neon"
        assert decision.fallback is not None and decision.fallback.id == "codex"
        ev_map = {ev.peer.id: ev for ev in decision.evaluations}
        assert ev_map["neon"].urgency > 35.0
        assert 19.0 < ev_map["codex"].urgency < 22.0
        assert ev_map["claude"].urgent is False
        assert ev_map["neon"].driving_account is not None
        assert ev_map["neon"].driving_account.email == "l@example.com"

    def test_ae3_excludes_blocked_disabled_standby_stale_expired_and_capped(self):
        burn = BurnSettings(enabled=True, home_peer="codex", peers=_peers())
        auto = AutoSwitchSettings(weekly_caps="1=40")
        snaps = {
            "agy": AccountsSnapshot(
                "1",
                (
                    _agy_acc("1", pct_weekly=100.0, hours_left=24.0),
                    _agy_acc("2", pct_weekly=53.0, hours_left=24.0, pct_5h=95.0),  # 5h blocked
                    _agy_acc("3", pct_weekly=20.0, hours_left=24.0, disabled=True),
                    _agy_acc("4", pct_weekly=20.0, hours_left=24.0, standby=True),
                    _agy_acc("5", pct_weekly=20.0, hours_left=24.0, age_s=700.0),  # stale >600s
                    _agy_acc(
                        "6",
                        pct_weekly=20.0,
                        hours_left=24.0,
                        recovery=UsageRecovery(kind="refresh-conflict", path="/tmp/x"),
                    ),
                ),
                NOW,
            ),
            "claude": AccountsSnapshot(
                "1",
                (
                    _claude_acc("1", pct_7d=45.0, hours_left=24.0),  # capped by weekly_caps 1=40
                    _claude_acc("2", pct_7d=20.0, hours_left=-2.0),  # expired window
                    _claude_acc("3", pct_7d=20.0, hours_left=24.0, rejected={"resets_at": _iso_in(2.0)}),
                ),
                NOW,
            ),
            "codex": AccountsSnapshot("1", (_codex_acc(pct_weekly=1.0, hours_left=114.0),), NOW),
        }
        decision = evaluate_burn(burn, auto, snaps, BurnState(), NOW)
        assert decision.primary is not None and decision.primary.id == "codex"
        assert decision.fallback is None
        ev_map = {ev.peer.id: ev for ev in decision.evaluations}
        assert ev_map["agy" if "agy" in ev_map else "neon"].usable is False
        assert ev_map["claude"].usable is False

    def test_first_24h_after_reset_suppressed_and_reverts_to_home(self):
        burn = BurnSettings(enabled=True, home_peer="codex", peers=_peers())
        # All peers only 6 hours into their 7-day window (162h remaining) -> pace suppressed
        snaps = {
            "agy": AccountsSnapshot("1", (_agy_acc(pct_weekly=0.0, hours_left=162.0),), NOW),
            "claude": AccountsSnapshot("1", (_claude_acc(pct_7d=0.0, hours_left=162.0),), NOW),
            "codex": AccountsSnapshot("1", (_codex_acc(pct_weekly=0.0, hours_left=162.0),), NOW),
        }
        decision = evaluate_burn(burn, AutoSwitchSettings(), snaps, BurnState(), NOW)
        assert decision.status == "home"
        assert decision.primary is not None and decision.primary.id == "codex"
        assert all(not ev.urgent for ev in decision.evaluations)

    def test_ae5_hysteresis_hold_gain_and_distinct_fallback_plus_bypass(self):
        burn = BurnSettings(
            enabled=True,
            home_peer="codex",
            min_hold_seconds=1800,
            min_urgency_gain=15.0,
            peers=_peers(),
        )
        # Neon urgency ~38.2, Codex urgency ~20.4; active is codex switched 100s ago -> held!
        snaps = {
            "agy": AccountsSnapshot("1", (_agy_acc(pct_weekly=53.0, hours_left=24.0),), NOW),
            "claude": AccountsSnapshot("1", (_claude_acc(pct_7d=42.0, hours_left=94.0),), NOW),
            "codex": AccountsSnapshot("1", (_codex_acc(pct_weekly=1.0, hours_left=114.0),), NOW),
        }
        state = BurnState(active_peer="codex", switched_at=NOW - 100.0)
        held = evaluate_burn(burn, AutoSwitchSettings(), snaps, state, NOW)
        assert held.status == "held-hysteresis"
        assert held.primary is not None and held.primary.id == "codex"
        # Fallback MUST be distinct from held primary (neon, NOT codex)!
        assert held.fallback is not None and held.fallback.id == "neon"

        # If hold passed but urgency gain < 15.0 -> still held
        snaps_close = {
            **snaps,
            "agy": AccountsSnapshot("1", (_agy_acc(pct_weekly=65.0, hours_left=24.0),), NOW),  # urgency ~24.2
        }
        old_state = BurnState(active_peer="codex", switched_at=NOW - 3600.0)
        held_gain = evaluate_burn(burn, AutoSwitchSettings(), snaps_close, old_state, NOW)
        assert held_gain.status == "held-hysteresis"
        assert held_gain.primary is not None and held_gain.primary.id == "codex"
        assert held_gain.fallback is not None and held_gain.fallback.id == "neon"

        # If active peer becomes unusable during hold -> bypass immediately!
        snaps_blocked = {
            **snaps,
            "codex": AccountsSnapshot("1", (_codex_acc(pct_weekly=1.0, pct_5h=95.0),), NOW),
        }
        bypassed = evaluate_burn(burn, AutoSwitchSettings(), snaps_blocked, state, NOW)
        assert bypassed.status == "active"
        assert bypassed.primary is not None and bypassed.primary.id == "neon"
        assert bypassed.fallback is not None and bypassed.fallback.id == "claude"

    def test_claude_missing_scoped_model_window_excluded(self):
        peers = (
            BurnPeer(
                id="fable",
                provider="claude",
                instance_id="claudeAgent",
                model="claude-fable",
                model_window="Fable",
            ),
            _peers()[2],
        )
        burn = BurnSettings(enabled=True, home_peer="codex", peers=peers)
        snaps = {
            "claude": AccountsSnapshot("1", (_claude_acc(pct_7d=10.0, hours_left=24.0, scoped=[]),), NOW),
            "codex": AccountsSnapshot("1", (_codex_acc(pct_weekly=1.0, hours_left=114.0),), NOW),
        }
        decision = evaluate_burn(burn, AutoSwitchSettings(), snaps, BurnState(), NOW)
        assert decision.primary is not None and decision.primary.id == "codex"
        assert decision.evaluations[0].usable is False
        assert "missing-model-window" in (decision.evaluations[0].unusable_reason or "")


class TestCachedDiskReadersAndCoordinator:
    def test_read_cached_disk_snapshots_without_network(self, tmp_path: Path):
        # Claude sequence + UsageStore
        (tmp_path / "sequence.json").write_text(
            json.dumps(
                {
                    "activeAccountNumber": 1,
                    "accounts": {
                        "1": {"email": "c@example.com", "organizationUuid": "org-1"}
                    },
                }
            ),
            encoding="utf-8",
        )
        store = UsageStore(tmp_path / "cache", clock=lambda: NOW)
        store.record(
            {
                "1": FetchRecord(
                    usage={
                        "five_hour": {"pct": 10.0, "resets_at": _iso_in(3.0)},
                        "seven_day": {"pct": 30.0, "resets_at": _iso_in(30.0)},
                    }
                )
            },
            {"1": ("c@example.com", "org-1")},
        )
        csnap = read_cached_claude_snapshot(tmp_path, NOW)
        assert len(csnap.accounts) == 1
        assert csnap.accounts[0].usage.decision_value() is not None

        # Codex sequence + usage-1.json (matching codex_usage_store.read_usage)
        codex_dir = tmp_path / "codex"
        codex_dir.mkdir()
        (codex_dir / "sequence.json").write_text(
            json.dumps(
                {
                    "activeAccountNumber": 1,
                    "accounts": {
                        "1": {
                            "email": "x@example.com",
                            "accountId": "acct-1",
                            "usageGeneration": "gen-1",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        (codex_dir / "usage-1.json").write_text(
            json.dumps(
                {
                    "schemaVersion": 1,
                    "number": 1,
                    "slotGeneration": "gen-1",
                    "fetchedAt": NOW - 20.0,
                    "windows": {
                        "fiveHour": {"usedPercent": 5.0, "resetsAt": _iso_in(4.0)},
                        "weekly": {"usedPercent": 10.0, "resetsAt": _iso_in(80.0)},
                    },
                }
            ),
            encoding="utf-8",
        )
        xsnap = read_cached_codex_snapshot(tmp_path, NOW)
        assert len(xsnap.accounts) == 1
        assert xsnap.accounts[0].usage.last_good is not None
        assert xsnap.accounts[0].usage.last_good["weekly"]["pct"] == 10.0

        # Antigravity sequence + usage-1.json (read-only, no tempdir cleanup or reconcile)
        agy_dir = tmp_path / "agy"
        agy_dir.mkdir()
        (agy_dir / "sequence.json").write_text(
            json.dumps({"activeAccountNumber": 1, "accounts": {"1": {"email": "a@example.com"}}}),
            encoding="utf-8",
        )
        (agy_dir / "usage-1.json").write_text(
            json.dumps(
                {
                    "fetchedAt": NOW - 15.0,
                    "attemptedAt": NOW - 15.0,
                    "error": None,
                    "recovery": None,
                    "lastGood": _agy_acc().usage.last_good,
                }
            ),
            encoding="utf-8",
        )
        asnap = read_cached_agy_snapshot(tmp_path, NOW)
        assert len(asnap.accounts) == 1
        assert asnap.accounts[0].usage.last_good is not None

    def test_coordinator_notifies_opt_in_and_respects_daemon_lock(self, tmp_path: Path):
        save_burn_peers(tmp_path, _peers())
        set_setting(tmp_path, "burn.enabled", "true")
        set_setting(tmp_path, "burn.homePeer", "codex")

        hub = SnapshotHub()
        hub.publish("agy", AccountsSnapshot("1", (_agy_acc(pct_weekly=53.0, hours_left=24.0),), NOW))
        hub.publish("claude", AccountsSnapshot("1", (_claude_acc(pct_7d=42.0, hours_left=94.0),), NOW))
        hub.publish("codex", AccountsSnapshot("1", (_codex_acc(pct_weekly=1.0, hours_left=114.0),), NOW))

        # Default notify.events does NOT send burn-switch
        runner_default = MagicMock(return_value=0)
        notifier_default = EventNotifier(
            NotifySettings(command="echo hi"),
            "burn",
            runner=runner_default,
            background=False,
        )
        events: list = []
        run_burn_once(
            tmp_path,
            now=NOW,
            fetch=False,
            hub=hub,
            notifier=notifier_default,
            on_event=events.append,
        )
        assert any(isinstance(e, BurnSwitchEvent) and e.to_peer == "neon" for e in events)
        assert runner_default.call_count == 0

        # Opt-in burn-switch DOES dispatch via EventNotifier
        save_burn_state(tmp_path, BurnState())
        runner_optin = MagicMock(return_value=0)
        notifier_optin = EventNotifier(
            NotifySettings(command="echo hi", events="burn-switch"),
            "burn",
            runner=runner_optin,
            background=False,
        )
        run_burn_once(
            tmp_path,
            now=NOW,
            fetch=False,
            hub=hub,
            notifier=notifier_optin,
        )
        assert runner_optin.call_count == 1
        assert runner_optin.call_args[0][2]["CCSWAP_EVENT"] == "burn-switch"

        # Daemon lifetime lock contention between two BurnCoordinators
        c1 = BurnCoordinator(tmp_path, AutoSwitchSettings(), lambda _: None, hub=hub, clock=lambda: NOW)
        c2 = BurnCoordinator(tmp_path, AutoSwitchSettings(), lambda _: None, hub=hub, clock=lambda: NOW)
        c1.claim()
        # Simulate another process holding the lock so hold_engine_lock refuses immediately
        (tmp_path / ".autoswitch-burn.pid").write_text("999999", encoding="utf-8")
        try:
            with pytest.raises(LockError):
                c2.claim()
            assert c1.tick() in (TickOutcome.NO_ACTION, TickOutcome.SWITCHED)
        finally:
            c1.stop()
            if c1._engine_lock is not None:
                c1._engine_lock.release()

    def test_unpolled_burn_providers_warns_when_polling_off(self):
        burn = BurnSettings(enabled=True, peers=_peers())
        assert unpolled_burn_providers(burn, AutoSwitchSettings(antigravity=False, codex_auto=False)) == ("agy", "codex")
        assert unpolled_burn_providers(burn, AutoSwitchSettings(antigravity=True, codex_auto=True)) == ()
