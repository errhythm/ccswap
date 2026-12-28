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

    def test_ae2_live_screenshot_ratios_pick_neon_primary_claude_fallback_by_edf(self):
        # Earliest-reset-first (EDF) across urgent peers:
        # Antigravity: 47% left (37% burnable before 90% gate), 24h (1.0d) left -> primary
        # Claude: 58% left (48% burnable), 94h (3.9d) left -> fallback (resets before Codex!)
        # Codex: 99% left (89% burnable), 114h (4.75d) left -> #3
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
        assert decision.fallback is not None and decision.fallback.id == "claude"
        ev_map = {ev.peer.id: ev for ev in decision.evaluations}
        assert ev_map["neon"].burnable_pct == pytest.approx(37.0)
        assert ev_map["neon"].urgency == pytest.approx(37.0)
        assert ev_map["claude"].urgent is True
        assert ev_map["codex"].urgent is True
        assert ev_map["neon"].driving_account is not None
        assert ev_map["neon"].driving_account.email == "l@example.com"
        assert "burnablePct" in ev_map["neon"].to_json()
        assert "projectedUnusedPct" not in ev_map["neon"].to_json()

    def test_live_regression_40h_neon_beats_idle_4_7d_codex(self):
        # Regression: Neon at 55% used (45% left, 35% burnable) resetting in 40h (1.7d)
        # MUST beat idle Codex at 1% used (99% left) resetting in 113h (4.7d), and must
        # STILL beat Codex even mid-burn at 65% used (35% left, 25% burnable) in 36h.
        burn = BurnSettings(enabled=True, home_peer="codex", peers=_peers())
        snaps_40h = {
            "agy": AccountsSnapshot(
                "2",
                (
                    _agy_acc("1", "m@example.com", pct_weekly=92.0, hours_left=40.0),
                    _agy_acc("2", "l@example.com", pct_weekly=55.0, hours_left=40.0),
                ),
                NOW,
            ),
            "claude": AccountsSnapshot(
                "2",
                (
                    _claude_acc("1", "m@example.com", pct_7d=46.0, hours_left=92.0),
                    _claude_acc("2", "e@example.com", pct_7d=83.0, hours_left=62.0),
                ),
                NOW,
            ),
            "codex": AccountsSnapshot(
                "2",
                (
                    _codex_acc("1", "m@example.com", pct_weekly=1.0, hours_left=113.0),
                    _codex_acc("2", "e@example.com", pct_weekly=70.0, hours_left=89.0),
                ),
                NOW,
            ),
        }
        d1 = evaluate_burn(burn, AutoSwitchSettings(), snaps_40h, BurnState(), NOW)
        assert d1.status == "active"
        assert d1.primary is not None and d1.primary.id == "neon"
        assert d1.fallback is not None and d1.fallback.id == "claude"
        # Multi-account provider picks soonest-resetting urgent account (#2 at 89h, not #1 at 113h)
        ev_map = {ev.peer.id: ev for ev in d1.evaluations}
        assert ev_map["codex"].driving_account is not None
        assert ev_map["codex"].driving_account.number == "2"

        # Mid-burn Neon (65% used, 35% left, 25% burnable in 36h) STILL beats idle Codex (99% in 108h)
        snaps_mid = {
            **snaps_40h,
            "agy": AccountsSnapshot("2", (_agy_acc("2", "l@example.com", pct_weekly=65.0, hours_left=36.0),), NOW),
            "codex": AccountsSnapshot("1", (_codex_acc("1", "m@example.com", pct_weekly=1.0, hours_left=108.0),), NOW),
        }
        d2 = evaluate_burn(burn, AutoSwitchSettings(), snaps_mid, BurnState(active_peer="codex", switched_at=NOW - 3600), NOW)
        assert d2.status == "active"
        assert d2.primary is not None and d2.primary.id == "neon"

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

    def test_fresh_reset_tie_breaks_to_home_and_all_nonurgent_reverts_home(self):
        burn = BurnSettings(enabled=True, home_peer="codex", peers=_peers())
        # Cold start when all peers freshly reset at identical timestamp -> home_peer wins as active
        snaps_fresh = {
            "agy": AccountsSnapshot("1", (_agy_acc(pct_weekly=0.0, hours_left=162.0),), NOW),
            "claude": AccountsSnapshot("1", (_claude_acc(pct_7d=0.0, hours_left=162.0),), NOW),
            "codex": AccountsSnapshot("1", (_codex_acc(pct_weekly=0.0, hours_left=162.0),), NOW),
        }
        cold = evaluate_burn(burn, AutoSwitchSettings(), snaps_fresh, BurnState(), NOW)
        assert cold.status == "active"
        assert cold.primary is not None and cold.primary.id == "codex"
        assert all(ev.urgent for ev in cold.evaluations)

        # Persisted non-home peer with identical fresh resets stays held-hysteresis (0 gain < min_urgency_gain)
        persisted = evaluate_burn(
            burn, AutoSwitchSettings(), snaps_fresh, BurnState(active_peer="neon", switched_at=NOW - 3600.0), NOW
        )
        assert persisted.status == "held-hysteresis"
        assert persisted.primary is not None and persisted.primary.id == "neon"

        # Freshly reset peer (0% used, 6.9d) does NOT beat peer expiring in 2d with 30% left
        snaps_mixed = {
            "agy": AccountsSnapshot("1", (_agy_acc(pct_weekly=0.0, hours_left=166.0),), NOW),
            "claude": AccountsSnapshot("1", (_claude_acc(pct_7d=70.0, hours_left=48.0),), NOW),
            "codex": AccountsSnapshot("1", (_codex_acc(pct_weekly=0.0, hours_left=166.0),), NOW),
        }
        mixed = evaluate_burn(burn, AutoSwitchSettings(), snaps_mixed, BurnState(), NOW)
        assert mixed.primary is not None and mixed.primary.id == "claude"

        # Genuine all-nonurgent reversion to home: all peers below 15% remaining (86% used -> 14% left)
        snaps_nonurgent = {
            "agy": AccountsSnapshot("1", (_agy_acc(pct_weekly=86.0, hours_left=48.0),), NOW),
            "claude": AccountsSnapshot("1", (_claude_acc(pct_7d=87.0, hours_left=24.0),), NOW),
            "codex": AccountsSnapshot("1", (_codex_acc(pct_weekly=86.0, hours_left=96.0),), NOW),
        }
        calm = evaluate_burn(burn, AutoSwitchSettings(), snaps_nonurgent, BurnState(), NOW)
        assert calm.status == "home"
        assert calm.primary is not None and calm.primary.id == "codex"
        # Non-urgent fallback picks soonest-resetting distinct eligible peer (claude at 24h before neon at 48h)
        assert calm.fallback is not None and calm.fallback.id == "claude"
        assert all(not ev.urgent for ev in calm.evaluations)

    def test_exact_remaining_and_burnable_headroom_boundaries_and_actual_days_left(self):
        burn = BurnSettings(enabled=True, home_peer="codex", min_unused_pct=15.0, peers=_peers())
        # Default 90% gate: 85% used -> 15% remaining, 5% burnable -> urgent; 85.1% -> 14.9% -> non-urgent
        snaps_rem = {
            "agy": AccountsSnapshot("1", (_agy_acc(pct_weekly=85.0, hours_left=1.0),), NOW),
            "claude": AccountsSnapshot("1", (_claude_acc(pct_7d=85.1, hours_left=1.0),), NOW),
            "codex": AccountsSnapshot("1", (_codex_acc(pct_weekly=86.0, hours_left=100.0),), NOW),
        }
        d_rem = evaluate_burn(burn, AutoSwitchSettings(), snaps_rem, BurnState(), NOW)
        ev_map = {ev.peer.id: ev for ev in d_rem.evaluations}
        assert ev_map["neon"].urgent is True
        assert ev_map["claude"].urgent is False
        # Actual days_left is preserved (1h = 1/24d < 0.25d), while urgency denominator floors at 0.25d
        assert ev_map["neon"].days_left == pytest.approx(1.0 / 24.0)
        assert ev_map["neon"].urgency == pytest.approx(5.0 / 0.25)

        # Lower weekly gate (80%): 78.0% used -> 2.0% burnable -> urgent; 78.1% -> 1.9% -> non-urgent
        auto_80 = AutoSwitchSettings(threshold=80.0)
        snaps_headroom = {
            "agy": AccountsSnapshot("1", (_agy_acc(pct_weekly=78.0, hours_left=24.0),), NOW),
            "claude": AccountsSnapshot("1", (_claude_acc(pct_7d=78.1, hours_left=24.0),), NOW),
            "codex": AccountsSnapshot("1", (_codex_acc(pct_weekly=79.0, hours_left=100.0),), NOW),
        }
        d_hr = evaluate_burn(burn, auto_80, snaps_headroom, BurnState(), NOW)
        ev_hr = {ev.peer.id: ev for ev in d_hr.evaluations}
        assert ev_hr["neon"].urgent is True
        assert ev_hr["neon"].burnable_pct == pytest.approx(2.0)
        assert ev_hr["claude"].urgent is False
        assert ev_hr["claude"].burnable_pct == pytest.approx(1.9)

        # Provider-specific threshold override (codex_threshold=80): 79% codex has 1% burnable -> non-urgent
        auto_codex_80 = AutoSwitchSettings(threshold=90.0, codex_threshold=80.0)
        d_ct = evaluate_burn(burn, auto_codex_80, snaps_headroom, BurnState(), NOW)
        ev_ct = {ev.peer.id: ev for ev in d_ct.evaluations}
        assert ev_ct["codex"].urgent is False
        assert ev_ct["codex"].burnable_pct == pytest.approx(1.0)

    def test_claude_weekly_caps_and_scoped_model_window_gates_and_actual_units(self):
        # 1. weekly_caps="1=40" with 33% actual usage and 90% 7d gate:
        #    cap_limit=40, effective_gate=36 -> remaining=7.0 actual, burnable=3.0 actual (NOT 7.5 cap-relative)
        burn_7d = BurnSettings(enabled=True, home_peer="codex", min_unused_pct=15.0, peers=_peers())
        auto_cap = AutoSwitchSettings(threshold=90.0, weekly_caps="1=40")
        snaps_cap = {
            "agy": AccountsSnapshot("1", (_agy_acc(pct_weekly=88.0, hours_left=48.0),), NOW),
            "claude": AccountsSnapshot("1", (_claude_acc("1", pct_7d=33.0, hours_left=24.0),), NOW),
            "codex": AccountsSnapshot("1", (_codex_acc("1", pct_weekly=50.0, hours_left=72.0),), NOW),
        }
        d_cap = evaluate_burn(burn_7d, auto_cap, snaps_cap, BurnState(), NOW)
        ev_claude = {ev.peer.id: ev for ev in d_cap.evaluations}["claude"]
        assert ev_claude.usable is True
        assert ev_claude.remaining_pct == pytest.approx(7.0)
        assert ev_claude.burnable_pct == pytest.approx(3.0)
        assert ev_claude.urgent is False

        # 2. Scoped model_window ("Fable") with model_thresholds="Fable=40" at 39% used:
        #    target_gate=40 -> burnable=1.0 (<2.0 -> non-urgent, NOT 51 using 90% account gate)
        fable_peers = (
            BurnPeer(
                id="fable",
                provider="claude",
                instance_id="claudeAgent",
                model="claude-fable",
                model_window="Fable",
            ),
            _peers()[2],
        )
        burn_fable = BurnSettings(enabled=True, home_peer="codex", peers=fable_peers)
        auto_fable = AutoSwitchSettings(threshold=90.0, model_thresholds="Fable=40")
        snaps_fable = {
            "claude": AccountsSnapshot(
                "1",
                (
                    _claude_acc(
                        "1",
                        pct_7d=10.0,
                        hours_left=48.0,
                        scoped=[{"name": "Fable", "pct": 39.0, "resets_at": _iso_in(24.0)}],
                    ),
                ),
                NOW,
            ),
            "codex": AccountsSnapshot("1", (_codex_acc("1", pct_weekly=50.0, hours_left=72.0),), NOW),
        }
        d_fable = evaluate_burn(burn_fable, auto_fable, snaps_fable, BurnState(), NOW)
        ev_fable = {ev.peer.id: ev for ev in d_fable.evaluations}["fable"]
        assert ev_fable.usable is True
        assert ev_fable.burnable_pct == pytest.approx(1.0)
        assert ev_fable.urgent is False

        # At 40% used on Fable with Fable=40 gate -> gate-blocked:Fable
        snaps_fable_blocked = {
            **snaps_fable,
            "claude": AccountsSnapshot(
                "1",
                (
                    _claude_acc(
                        "1",
                        pct_7d=10.0,
                        hours_left=48.0,
                        scoped=[{"name": "Fable", "pct": 40.0, "resets_at": _iso_in(24.0)}],
                    ),
                ),
                NOW,
            ),
        }
        d_fb = evaluate_burn(burn_fable, auto_fable, snaps_fable_blocked, BurnState(), NOW)
        ev_fb = {ev.peer.id: ev for ev in d_fb.evaluations}["fable"]
        assert ev_fb.usable is False
        assert ev_fb.unusable_reason == "gate-blocked:Fable"

        # Account-wide 7d slack clamps scoped Fable burnable (Fable 10% used, 7d 89% used -> 1% burnable)
        snaps_7d_tight = {
            **snaps_fable,
            "claude": AccountsSnapshot(
                "1",
                (
                    _claude_acc(
                        "1",
                        pct_7d=89.0,
                        hours_left=48.0,
                        scoped=[{"name": "Fable", "pct": 10.0, "resets_at": _iso_in(24.0)}],
                    ),
                ),
                NOW,
            ),
        }
        d_tight = evaluate_burn(burn_fable, AutoSwitchSettings(threshold=90.0), snaps_7d_tight, BurnState(), NOW)
        ev_tight = {ev.peer.id: ev for ev in d_tight.evaluations}["fable"]
        assert ev_tight.usable is True
        assert ev_tight.burnable_pct == pytest.approx(1.0)
        assert ev_tight.urgent is False

    def test_ae5_hysteresis_hold_reset_lead_gain_imminent_and_bypass(self):
        burn = BurnSettings(
            enabled=True,
            home_peer="codex",
            min_hold_seconds=1800,
            min_urgency_gain=15.0,
            peers=_peers(),
        )
        # Active is codex switched 100s ago; neon resets in 24h (> hold window) -> held during hold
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

        # Once hold passes, earlier reset by >=3600s switches UNCONDITIONALLY (even if urgency gain < 15.0)
        old_state = BurnState(active_peer="codex", switched_at=NOW - 3600.0)
        snaps_exact_1h = {
            "agy": AccountsSnapshot("1", (_agy_acc(pct_weekly=60.0, hours_left=47.0),), NOW),
            "claude": AccountsSnapshot("1", (_claude_acc(pct_7d=42.0, hours_left=94.0),), NOW),
            "codex": AccountsSnapshot("1", (_codex_acc(pct_weekly=10.0, hours_left=48.0),), NOW),
        }
        switched_1h = evaluate_burn(burn, AutoSwitchSettings(), snaps_exact_1h, old_state, NOW)
        assert switched_1h.status == "active"
        assert switched_1h.primary is not None and switched_1h.primary.id == "neon"

        # Rolling 1-hour hysteresis straddling a clock-hour boundary:
        # Pick a base time at :10 past an hour so +47.5h is :40 and +48.0h is :10 next hour (30m apart < 1h)
        base_straddle = 1_800_000_600.0  # 10m past an hour
        snaps_jitter = {
            "agy": AccountsSnapshot("1", (_agy_acc(pct_weekly=50.0, hours_left=47.5),), base_straddle),
            "claude": AccountsSnapshot("1", (_claude_acc(pct_7d=42.0, hours_left=94.0),), base_straddle),
            "codex": AccountsSnapshot("1", (_codex_acc(pct_weekly=40.0, hours_left=48.0),), base_straddle),
        }
        # Re-anchor timestamps to base_straddle
        for k, snap in list(snaps_jitter.items()):
            acc = snap.accounts[0]
            lg = dict(acc.usage.last_good)
            if k == "agy":
                lg["scoped"] = [{**w, "resets_at": _iso_in(47.5 if w["window"] == "weekly" else 4.0, base_straddle)} for w in lg["scoped"]]
            elif k == "codex":
                lg["weekly"] = {**lg["weekly"], "resets_at": _iso_in(48.0, base_straddle)}
                lg["five_hour"] = {**lg["five_hour"], "resets_at": _iso_in(4.0, base_straddle)}
            else:
                lg["seven_day"] = {**lg["seven_day"], "resets_at": _iso_in(94.0, base_straddle)}
                lg["five_hour"] = {**lg["five_hour"], "resets_at": _iso_in(4.0, base_straddle)}
            snaps_jitter[k] = AccountsSnapshot(
                snap.active_number,
                (AccountSnapshot(**{**acc.__dict__, "usage": UsageEntry(last_good=lg, fetched_at=base_straddle - 30.0, age_s=30.0)}),),
                base_straddle,
            )
        held_jitter = evaluate_burn(
            burn, AutoSwitchSettings(), snaps_jitter, BurnState(active_peer="codex", switched_at=base_straddle - 3600.0), base_straddle
        )
        assert held_jitter.status == "held-hysteresis"
        assert held_jitter.primary is not None and held_jitter.primary.id == "codex"
        assert held_jitter.fallback is not None and held_jitter.fallback.id == "neon"

        # Exact min_urgency_gain equality within <1h reset lead switches!
        # Both reset at 24h (1.0d): codex 70% used -> 20%/d; neon 55% used -> 35%/d (gain = exactly 15.0)
        snaps_exact_gain = {
            "agy": AccountsSnapshot("1", (_agy_acc(pct_weekly=55.0, hours_left=24.0),), NOW),
            "claude": AccountsSnapshot("1", (_claude_acc(pct_7d=42.0, hours_left=94.0),), NOW),
            "codex": AccountsSnapshot("1", (_codex_acc(pct_weekly=70.0, hours_left=24.0),), NOW),
        }
        eq_gain = evaluate_burn(burn, AutoSwitchSettings(), snaps_exact_gain, old_state, NOW)
        assert eq_gain.status == "active"
        assert eq_gain.primary is not None and eq_gain.primary.id == "neon"

        # Bypass hold when active peer drops out of urgency (86% used -> 14% left) while candidate is urgent
        snaps_drained = {
            **snaps,
            "codex": AccountsSnapshot("1", (_codex_acc(pct_weekly=86.0, hours_left=114.0),), NOW),
        }
        drained = evaluate_burn(burn, AutoSwitchSettings(), snaps_drained, state, NOW)
        assert drained.status == "active"
        assert drained.primary is not None and drained.primary.id == "neon"

        # Bypass hold when urgent candidate expires within min_hold_seconds (10m < 30m hold)
        snaps_imminent = {
            **snaps,
            "agy": AccountsSnapshot("1", (_agy_acc(pct_weekly=50.0, hours_left=10.0 / 60.0),), NOW),
        }
        imminent = evaluate_burn(burn, AutoSwitchSettings(), snaps_imminent, state, NOW)
        assert imminent.status == "active"
        assert imminent.primary is not None and imminent.primary.id == "neon"

        # Bypass hold immediately when active peer becomes unusable (5h gate) or T3-ineligible
        snaps_blocked = {
            **snaps,
            "codex": AccountsSnapshot("1", (_codex_acc(pct_weekly=1.0, pct_5h=95.0),), NOW),
        }
        bypassed = evaluate_burn(burn, AutoSwitchSettings(), snaps_blocked, state, NOW)
        assert bypassed.status == "active"
        assert bypassed.primary is not None and bypassed.primary.id == "neon"
        assert bypassed.fallback is not None and bypassed.fallback.id == "claude"

        t3_bypass = evaluate_burn(
            burn,
            AutoSwitchSettings(),
            snaps,
            state,
            NOW,
            t3_eligibility={"neon": (True, None), "claude": (True, None), "codex": (False, "disabled")},
        )
        assert t3_bypass.status == "active"
        assert t3_bypass.primary is not None and t3_bypass.primary.id == "neon"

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

        # Antigravity accounts.json + usage-1.json (read-only, no tempdir cleanup or reconcile)
        agy_dir = tmp_path / "agy"
        agy_dir.mkdir()
        (agy_dir / "accounts.json").write_text(
            json.dumps({"version": 1, "accounts": {"1": {"email": "a@example.com"}}}),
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

        snaps = {
            "agy": AccountsSnapshot("1", (_agy_acc(pct_weekly=53.0, hours_left=24.0),), NOW),
            "claude": AccountsSnapshot("1", (_claude_acc(pct_7d=42.0, hours_left=94.0),), NOW),
            "codex": AccountsSnapshot("1", (_codex_acc(pct_weekly=1.0, hours_left=114.0),), NOW),
        }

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
            snapshots=snaps,
            notifier=notifier_default,
            on_event=events.append,
        )
        switches = [e for e in events if isinstance(e, BurnSwitchEvent)]
        assert any(e.to_peer == "neon" for e in switches)
        assert all(e.applied is False and "would switch" in e.human() for e in switches)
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
            snapshots=snaps,
            notifier=notifier_optin,
        )
        # With t3Sync off nothing was switched, so even opt-in sends no notification
        assert runner_optin.call_count == 0

        # An applied switch (t3Sync on) does dispatch via EventNotifier when opted in
        notifier_optin.handle(BurnSwitchEvent(from_peer=None, to_peer="neon", fallback_peer=None, reason="r"))
        assert runner_optin.call_count == 1
        assert runner_optin.call_args[0][2]["CCSWAP_EVENT"] == "burn-switch"

        # Daemon lifetime lock contention between two BurnCoordinators
        c1 = BurnCoordinator(tmp_path, AutoSwitchSettings(), lambda _: None, clock=lambda: NOW)
        c2 = BurnCoordinator(tmp_path, AutoSwitchSettings(), lambda _: None, clock=lambda: NOW)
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

    def test_a_closed_output_ends_the_burn_loop(self, tmp_path, monkeypatch):
        def closed(_event):
            raise BrokenPipeError

        monkeypatch.setattr("ccswap.burn_runner.run_burn_once", MagicMock(side_effect=ValueError))
        engine = BurnCoordinator(tmp_path, AutoSwitchSettings(interval_seconds=60), closed)
        assert engine.run_loop() == 0

    def test_unpolled_burn_providers_warns_when_polling_off(self):
        burn = BurnSettings(enabled=True, peers=_peers())
        assert unpolled_burn_providers(burn, AutoSwitchSettings(antigravity=False, codex_auto=False)) == ("agy", "codex")
        assert unpolled_burn_providers(burn, AutoSwitchSettings(antigravity=True, codex_auto=True)) == ()

    def test_read_cached_agy_ignores_inflight_poll_journal_but_keeps_stale_and_conflict(self, tmp_path: Path):
        import os

        agy_dir = tmp_path / "agy"
        agy_dir.mkdir()
        (agy_dir / "accounts.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "activeAccountNumber": 1,
                    "accounts": {
                        "1": {"email": "inflight@example.com"},
                        "2": {"email": "stale@example.com"},
                        "3": {"email": "conflict@example.com"},
                        "4": {"email": "reconciling@example.com"},
                    },
                }
            ),
            encoding="utf-8",
        )
        # 1: Active in-flight poll journal (fresh mtime inside ccswap-agy-*)
        live_dir = agy_dir / "ccswap-agy-live123" / ".gemini" / "antigravity-cli"
        live_dir.mkdir(parents=True)
        live_token = live_dir / "antigravity-oauth-token"
        live_token.write_text("{}", encoding="utf-8")
        os.utime(live_token, (NOW - 3.0, NOW - 3.0))
        (agy_dir / "usage-1.json").write_text(
            json.dumps(
                {
                    "fetchedAt": NOW - 60.0,
                    "attemptedAt": NOW - 60.0,
                    "error": None,
                    "recovery": {"kind": "refresh-persistence", "path": str(live_token)},
                    "lastGood": _agy_acc().usage.last_good,
                }
            ),
            encoding="utf-8",
        )
        # 2: Stale refresh-persistence (mtime 240s old > 2*45s + 120s grace) -> still recovery-required
        stale_dir = agy_dir / "ccswap-agy-stale456" / ".gemini" / "antigravity-cli"
        stale_dir.mkdir(parents=True)
        stale_token = stale_dir / "antigravity-oauth-token"
        stale_token.write_text("{}", encoding="utf-8")
        os.utime(stale_token, (NOW - 240.0, NOW - 240.0))
        (agy_dir / "usage-2.json").write_text(
            json.dumps(
                {
                    "fetchedAt": NOW - 60.0,
                    "attemptedAt": NOW - 60.0,
                    "error": None,
                    "recovery": {"kind": "refresh-persistence", "path": str(stale_token)},
                    "lastGood": _agy_acc().usage.last_good,
                }
            ),
            encoding="utf-8",
        )
        # 3: Real refresh-conflict (even if fresh) -> still recovery-required
        conflict_file = agy_dir / "refresh-conflict-3-123.json"
        conflict_file.write_text("{}", encoding="utf-8")
        os.utime(conflict_file, (NOW - 2.0, NOW - 2.0))
        (agy_dir / "usage-3.json").write_text(
            json.dumps(
                {
                    "fetchedAt": NOW - 60.0,
                    "attemptedAt": NOW - 60.0,
                    "error": None,
                    "recovery": {"kind": "refresh-conflict", "path": str(conflict_file)},
                    "lastGood": _agy_acc().usage.last_good,
                }
            ),
            encoding="utf-8",
        )

        # 4: Interrupted poll awaiting _reconcile_interrupted on next 60s tick (mtime 120s old, < 210s)
        reconcile_dir = agy_dir / "ccswap-agy-rec789" / ".gemini" / "antigravity-cli"
        reconcile_dir.mkdir(parents=True)
        reconcile_token = reconcile_dir / "antigravity-oauth-token"
        reconcile_token.write_text("{}", encoding="utf-8")
        os.utime(reconcile_token, (NOW - 120.0, NOW - 120.0))
        (agy_dir / "usage-4.json").write_text(
            json.dumps(
                {
                    "fetchedAt": NOW - 60.0,
                    "attemptedAt": NOW - 60.0,
                    "error": None,
                    "recovery": {"kind": "refresh-persistence", "path": str(reconcile_token)},
                    "lastGood": _agy_acc().usage.last_good,
                }
            ),
            encoding="utf-8",
        )

        snap = read_cached_agy_snapshot(tmp_path, NOW)
        by_num = {a.number: a for a in snap.accounts}
        assert by_num["1"].usage.recovery is None
        assert by_num["1"].switchable is True
        assert by_num["2"].usage.recovery is not None
        assert by_num["2"].switchable is False
        assert by_num["3"].usage.recovery is not None
        assert by_num["3"].switchable is False
        assert by_num["4"].usage.recovery is None
        assert by_num["4"].switchable is True
