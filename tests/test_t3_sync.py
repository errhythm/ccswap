"""Tests for atomic T3 Code settings.json sync and manual-override detection."""

from __future__ import annotations

import json
import os
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from ccswap.burn_state import BurnState
from ccswap.models import AccountSnapshot, AccountsSnapshot
from ccswap.settings import AutoSwitchSettings, BurnPeer, BurnSettings
from ccswap.t3_sync import peer_to_model_selection, sync_t3_settings, validate_t3_instance
from ccswap.usage_store import UsageEntry

NOW = 1_800_000_000.0


def _iso_in(hours: float) -> str:
    return datetime.fromtimestamp(NOW + hours * 3600.0, tz=timezone.utc).isoformat()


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


def _live_snaps() -> dict[str, AccountsSnapshot]:
    return {
        "agy": AccountsSnapshot(
            "2",
            (
                AccountSnapshot(
                    number="2",
                    email="l@example.com",
                    org_name="Antigravity",
                    org_uuid="",
                    is_active=True,
                    kind="oauth",
                    switchable=True,
                    usage=UsageEntry(
                        last_good={
                            "scoped": [
                                {
                                    "name": "Gemini Models",
                                    "group": "Gemini Models",
                                    "window": "weekly",
                                    "bucket_id": "g-w",
                                    "bucket_name": "Gemini",
                                    "pct": 53.0,
                                    "resets_at": _iso_in(24.0),
                                }
                            ]
                        },
                        fetched_at=NOW - 30.0,
                        age_s=30.0,
                    ),
                ),
            ),
            NOW,
        ),
        "claude": AccountsSnapshot(
            "1",
            (
                AccountSnapshot(
                    number="1",
                    email="c@example.com",
                    org_name="personal",
                    org_uuid="o1",
                    is_active=True,
                    kind="oauth",
                    switchable=True,
                    usage=UsageEntry(
                        last_good={
                            "five_hour": {"pct": 10.0, "resets_at": _iso_in(3.0)},
                            "seven_day": {"pct": 42.0, "resets_at": _iso_in(94.0)},
                        },
                        fetched_at=NOW - 30.0,
                        age_s=30.0,
                    ),
                ),
            ),
            NOW,
        ),
        "codex": AccountsSnapshot(
            "1",
            (
                AccountSnapshot(
                    number="1",
                    email="x@example.com",
                    org_name="Pro",
                    org_uuid="a1",
                    is_active=True,
                    kind="oauth",
                    switchable=True,
                    usage=UsageEntry(
                        last_good={
                            "five_hour": {"pct": 5.0, "resets_at": _iso_in(4.0)},
                            "weekly": {"pct": 1.0, "resets_at": _iso_in(114.0)},
                        },
                        fetched_at=NOW - 30.0,
                        age_s=30.0,
                    ),
                ),
            ),
            NOW,
        ),
    }


def _base_t3_settings() -> dict:
    return {
        "promptSuggestionsEnabled": True,
        "defaultModelSelection": {
            "instanceId": "codex",
            "model": "gpt-6.3-astra",
            "options": [{"id": "reasoningEffort", "value": "high"}],
        },
        "projectSettingsOverrides": {
            "proj-1": {
                "defaultModelSelection": {
                    "instanceId": "claudeAgent",
                    "model": "claude-opus-5-5",
                    "options": [],
                }
            }
        },
        "providerInstances": {
            "antigravity": {"driver": "antigravity", "enabled": True},
            "claudeAgent": {"driver": "claudeAgent", "enabled": True},
            "codex": {"driver": "codex", "enabled": True},
        },
    }


class TestT3InstanceValidation:
    def test_mirrors_t3_default_enabled_and_disabled_drivers(self):
        peers = {p.id: p for p in _peers()}
        empty_t3: dict = {}
        # codex & claudeAgent enabled by default when absent; antigravity disabled by default
        assert validate_t3_instance(empty_t3, peers["codex"]) == (True, None)
        assert validate_t3_instance(empty_t3, peers["claude"]) == (True, None)
        assert validate_t3_instance(empty_t3, peers["neon"])[0] is False

        # Nested config.enabled = false and driver mismatch rejected
        t3_nested = {
            "providerInstances": {
                "antigravity": {"driver": "antigravity", "enabled": True, "config": {"enabled": False}},
                "codex": {"driver": "grok", "enabled": True},
            }
        }
        assert validate_t3_instance(t3_nested, peers["neon"])[0] is False
        assert validate_t3_instance(t3_nested, peers["codex"])[0] is False


class TestT3SettingsSync:
    def test_ae2_sync_preserves_project_overrides_and_permissions(self, tmp_path: Path):
        t3_dir = tmp_path / "userdata"
        t3_dir.mkdir(mode=0o755)
        os.chmod(t3_dir, 0o755)
        t3_file = t3_dir / "settings.json"
        t3_file.write_text(json.dumps(_base_t3_settings(), indent=2) + "\n", encoding="utf-8")
        os.chmod(t3_file, 0o644)

        burn = BurnSettings(enabled=True, home_peer="codex", t3_sync=True, peers=_peers())
        res = sync_t3_settings(t3_file, burn, AutoSwitchSettings(), _live_snaps(), BurnState(), NOW)
        assert res.status == "synced"
        assert res.wrote is True

        written = json.loads(t3_file.read_text(encoding="utf-8"))
        assert written["defaultModelSelection"] == peer_to_model_selection(_peers()[0])
        assert written["fallbackModelSelection"] == peer_to_model_selection(_peers()[1])
        assert written["projectSettingsOverrides"] == _base_t3_settings()["projectSettingsOverrides"]
        assert written["promptSuggestionsEnabled"] is True
        # Parent dir mode and file mode must NOT be clobbered to 0o700 / 0o600
        if sys.platform != "win32":
            assert stat.S_IMODE(t3_dir.stat().st_mode) == 0o755
            assert stat.S_IMODE(t3_file.stat().st_mode) == 0o644

        # Second identical tick is a clean no-op
        mtime_before = t3_file.stat().st_mtime_ns
        res2 = sync_t3_settings(t3_file, burn, AutoSwitchSettings(), _live_snaps(), res.next_state, NOW + 60)
        assert res2.status == "no-op"
        assert res2.wrote is False
        assert t3_file.stat().st_mtime_ns == mtime_before

    def test_sync_keeps_non_ascii_text_unescaped(self, tmp_path: Path):
        t3_file = tmp_path / "settings.json"
        data = _base_t3_settings()
        data["displayName"] = "Café 日本"
        t3_file.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

        burn = BurnSettings(enabled=True, home_peer="codex", t3_sync=True, peers=_peers())
        res = sync_t3_settings(t3_file, burn, AutoSwitchSettings(), _live_snaps(), BurnState(), NOW)
        assert res.wrote is True

        raw = t3_file.read_text(encoding="utf-8")
        assert "Café 日本" in raw
        assert "\\u" not in raw

    def test_ae4_manual_override_including_null_and_repeat_cooldown(self, tmp_path: Path):
        t3_file = tmp_path / "settings.json"
        t3_file.write_text(json.dumps(_base_t3_settings(), indent=2) + "\n", encoding="utf-8")
        burn = BurnSettings(
            enabled=True,
            home_peer="codex",
            t3_sync=True,
            manual_override_cooldown_seconds=3600,
            peers=_peers(),
        )
        # Initial sync writes neon
        s1 = sync_t3_settings(t3_file, burn, AutoSwitchSettings(), _live_snaps(), BurnState(), NOW)
        assert s1.status == "synced"

        # User clears defaultModelSelection to null in T3 Settings
        data = json.loads(t3_file.read_text(encoding="utf-8"))
        data["defaultModelSelection"] = None
        t3_file.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

        s2 = sync_t3_settings(t3_file, burn, AutoSwitchSettings(), _live_snaps(), s1.next_state, NOW + 60)
        assert s2.status == "paused-manual-override"
        assert s2.wrote is False
        assert s2.next_state.manual_override_observed_set is True
        assert s2.next_state.manual_override_observed is None
        assert json.loads(t3_file.read_text(encoding="utf-8"))["defaultModelSelection"] is None

        # After cooldown expires, ccswap resumes and clears override markers
        s3 = sync_t3_settings(
            t3_file, burn, AutoSwitchSettings(), _live_snaps(), s2.next_state, NOW + 3700
        )
        assert s3.status == "synced"
        assert s3.wrote is True
        assert s3.next_state.manual_override_observed_set is False
        assert s3.next_state.manual_override_until is None

        # Repeating the exact same override (clearing to null again) starts a fresh cooldown!
        data = json.loads(t3_file.read_text(encoding="utf-8"))
        data["defaultModelSelection"] = None
        t3_file.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        s4 = sync_t3_settings(
            t3_file, burn, AutoSwitchSettings(), _live_snaps(), s3.next_state, NOW + 3760
        )
        assert s4.status == "paused-manual-override"
        assert s4.wrote is False

    def test_single_eligible_peer_clears_stale_fallback_to_null(self, tmp_path: Path):
        t3_file = tmp_path / "settings.json"
        raw = _base_t3_settings()
        raw["fallbackModelSelection"] = {"instanceId": "grok", "model": "grok-4", "options": []}
        raw["providerInstances"]["claudeAgent"]["enabled"] = False
        raw["providerInstances"]["codex"]["enabled"] = False
        t3_file.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")

        burn = BurnSettings(enabled=True, home_peer="codex", t3_sync=True, peers=_peers())
        res = sync_t3_settings(t3_file, burn, AutoSwitchSettings(), _live_snaps(), BurnState(), NOW)
        assert res.status == "synced"
        written = json.loads(t3_file.read_text(encoding="utf-8"))
        assert written["defaultModelSelection"]["instanceId"] == "antigravity"
        assert written["fallbackModelSelection"] is None

    def test_ae6_missing_or_malformed_json_fails_safely(self, tmp_path: Path):
        burn = BurnSettings(enabled=True, home_peer="codex", t3_sync=True, peers=_peers())
        missing = tmp_path / "does-not-exist.json"
        r1 = sync_t3_settings(missing, burn, AutoSwitchSettings(), _live_snaps(), BurnState(), NOW)
        assert r1.status == "missing-t3-settings"
        assert not missing.exists()

        broken = tmp_path / "broken.json"
        broken.write_text("{not valid json", encoding="utf-8")
        r2 = sync_t3_settings(broken, burn, AutoSwitchSettings(), _live_snaps(), BurnState(), NOW)
        assert r2.status == "invalid-t3-settings"
        assert broken.read_text(encoding="utf-8") == "{not valid json"

    def test_failed_write_does_not_advance_state(self, tmp_path: Path):
        t3_file = tmp_path / "settings.json"
        t3_file.write_text(json.dumps(_base_t3_settings(), indent=2) + "\n", encoding="utf-8")
        burn = BurnSettings(enabled=True, home_peer="codex", t3_sync=True, peers=_peers())
        initial = BurnState(active_peer="codex", switched_at=NOW - 5000.0)
        with patch("ccswap.t3_sync.atomic_write_text", side_effect=OSError("disk full")):
            res = sync_t3_settings(t3_file, burn, AutoSwitchSettings(), _live_snaps(), initial, NOW)
        assert res.status == "write-failed"
        assert res.wrote is False
        assert res.next_state.active_peer == "codex"
        assert res.next_state.switched_at == NOW - 5000.0
        assert res.next_state.last_written_default is None

    def test_symlink_target_preserved_and_conflict_retry_recovers(self, tmp_path: Path):
        real_file = tmp_path / "real_settings.json"
        real_file.write_text(json.dumps(_base_t3_settings(), indent=2) + "\n", encoding="utf-8")
        link_file = tmp_path / "settings.json"
        link_file.symlink_to(real_file)

        burn = BurnSettings(enabled=True, home_peer="codex", t3_sync=True, peers=_peers())
        calls = {"n": 0}
        from ccswap import t3_sync as mod

        orig_fp = mod._file_fingerprint

        def mutating_fp(resolved: Path):
            calls["n"] += 1
            if calls["n"] == 2:
                # Simulate T3 writing an unrelated key right before publish on attempt 1
                updated = json.loads(resolved.read_text(encoding="utf-8"))
                updated["idleCompaction"] = "always"
                resolved.write_text(json.dumps(updated, indent=2) + "\n", encoding="utf-8")
            return orig_fp(resolved)

        with patch.object(mod, "_file_fingerprint", side_effect=mutating_fp):
            res = sync_t3_settings(link_file, burn, AutoSwitchSettings(), _live_snaps(), BurnState(), NOW)

        assert res.status == "synced"
        assert link_file.is_symlink()
        written = json.loads(real_file.read_text(encoding="utf-8"))
        # Both T3's concurrent edit AND ccswap's update survived the retry!
        assert written["idleCompaction"] == "always"
        assert written["defaultModelSelection"]["instanceId"] == "antigravity"

    def test_full_lifecycle_f1_override_f2_and_revert_to_home_f3(self, tmp_path: Path):
        t3_file = tmp_path / "settings.json"
        t3_file.write_text(json.dumps(_base_t3_settings(), indent=2) + "\n", encoding="utf-8")
        burn = BurnSettings(
            enabled=True,
            home_peer="codex",
            t3_sync=True,
            min_hold_seconds=1800,
            manual_override_cooldown_seconds=3600,
            peers=_peers(),
        )
        # F1: Neon urgent -> switches default to neon, fallback to claude (94h < codex 114h)
        r1 = sync_t3_settings(t3_file, burn, AutoSwitchSettings(), _live_snaps(), BurnState(), NOW)
        assert r1.status == "synced"
        assert r1.decision.primary is not None and r1.decision.primary.id == "neon"
        assert r1.decision.fallback is not None and r1.decision.fallback.id == "claude"

        # F2: User manually switches to claude -> pauses for cooldown
        raw = json.loads(t3_file.read_text(encoding="utf-8"))
        raw["defaultModelSelection"] = {"instanceId": "claudeAgent", "model": "claude-opus-5-5", "options": []}
        t3_file.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
        r2 = sync_t3_settings(t3_file, burn, AutoSwitchSettings(), _live_snaps(), r1.next_state, NOW + 300)
        assert r2.status == "paused-manual-override"
        assert json.loads(t3_file.read_text(encoding="utf-8"))["defaultModelSelection"]["instanceId"] == "claudeAgent"

        # F3: After cooldown + all peers non-urgent (<15% remaining) -> reverts to homePeer (codex)
        fresh_t = NOW + 5000
        iso_fresh = datetime.fromtimestamp(fresh_t + 162 * 3600.0, tz=timezone.utc).isoformat()
        calm_snaps = {
            "agy": AccountsSnapshot(
                "2",
                (
                    AccountSnapshot(
                        number="2", email="l@example.com", org_name="Antigravity", org_uuid="",
                        is_active=True, kind="oauth", switchable=True,
                        usage=UsageEntry(
                            last_good={
                                "scoped": [
                                    {
                                        "name": "Gemini Models", "group": "Gemini Models",
                                        "window": "weekly", "bucket_id": "g-w", "bucket_name": "Gemini",
                                        "pct": 87.0, "resets_at": iso_fresh,
                                    }
                                ]
                            },
                            fetched_at=fresh_t - 20.0, age_s=20.0,
                        ),
                    ),
                ),
                fresh_t,
            ),
            "claude": AccountsSnapshot(
                "1",
                (
                    AccountSnapshot(
                        number="1", email="c@example.com", org_name="personal", org_uuid="o1",
                        is_active=True, kind="oauth", switchable=True,
                        usage=UsageEntry(
                            last_good={"seven_day": {"pct": 87.0, "resets_at": iso_fresh}},
                            fetched_at=fresh_t - 20.0, age_s=20.0,
                        ),
                    ),
                ),
                fresh_t,
            ),
            "codex": AccountsSnapshot(
                "1",
                (
                    AccountSnapshot(
                        number="1", email="x@example.com", org_name="Pro", org_uuid="a1",
                        is_active=True, kind="oauth", switchable=True,
                        usage=UsageEntry(
                            last_good={"weekly": {"pct": 87.0, "resets_at": iso_fresh}},
                            fetched_at=fresh_t - 20.0, age_s=20.0,
                        ),
                    ),
                ),
                fresh_t,
            ),
        }
        r3 = sync_t3_settings(t3_file, burn, AutoSwitchSettings(), calm_snaps, r2.next_state, fresh_t)
        assert r3.status == "synced"
        assert r3.decision.status == "home"
        assert r3.decision.primary is not None and r3.decision.primary.id == "codex"
        written = json.loads(t3_file.read_text(encoding="utf-8"))
        assert written["defaultModelSelection"]["instanceId"] == "codex"
