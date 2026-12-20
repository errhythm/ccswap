"""CLI tests for `ccswap burn` subcommands and `ccswap auto` burn integration."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from ccswap import cli
from ccswap.burn_state import BurnState, load_burn_state, save_burn_state
from ccswap.settings import load_burn_settings, set_setting


def _iso_in(hours: float, now: float) -> str:
    return datetime.fromtimestamp(now + hours * 3600.0, tz=timezone.utc).isoformat()


def _seed_cached_stores(backup_root: Path, now: float) -> None:
    from ccswap.usage_store import FetchRecord, UsageStore

    # Claude
    (backup_root / "sequence.json").write_text(
        json.dumps(
            {
                "activeAccountNumber": 1,
                "accounts": {"1": {"email": "c@example.com", "organizationUuid": "o1"}},
            }
        ),
        encoding="utf-8",
    )
    store = UsageStore(backup_root / "cache", clock=lambda: now)
    store.record(
        {
            "1": FetchRecord(
                usage={
                    "five_hour": {"pct": 10.0, "resets_at": _iso_in(3.0, now)},
                    "seven_day": {"pct": 42.0, "resets_at": _iso_in(94.0, now)},
                }
            )
        },
        {"1": ("c@example.com", "o1")},
    )

    # Codex
    codex_dir = backup_root / "codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    (codex_dir / "sequence.json").write_text(
        json.dumps(
            {
                "activeAccountNumber": 1,
                "accounts": {
                    "1": {"email": "x@example.com", "accountId": "a1", "usageGeneration": "g1"}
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
                "slotGeneration": "g1",
                "fetchedAt": now - 15.0,
                "windows": {
                    "fiveHour": {"usedPercent": 5.0, "resetsAt": _iso_in(4.0, now)},
                    "weekly": {"usedPercent": 1.0, "resetsAt": _iso_in(114.0, now)},
                },
            }
        ),
        encoding="utf-8",
    )

    # Antigravity
    agy_dir = backup_root / "agy"
    agy_dir.mkdir(parents=True, exist_ok=True)
    (agy_dir / "accounts.json").write_text(
        json.dumps({"version": 1, "accounts": {"1": {"email": "l@example.com"}}}),
        encoding="utf-8",
    )
    (agy_dir / "usage-1.json").write_text(
        json.dumps(
            {
                "fetchedAt": now - 15.0,
                "attemptedAt": now - 15.0,
                "error": None,
                "recovery": None,
                "lastGood": {
                    "scoped": [
                        {
                            "name": "Gemini Models",
                            "group": "Gemini Models",
                            "window": "weekly",
                            "bucket_id": "g-w",
                            "bucket_name": "Gemini",
                            "pct": 53.0,
                            "resets_at": _iso_in(24.0, now),
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )


class TestBurnCli:
    def test_add_list_remove_peers_and_status_json(self, tmp_path: Path, capsys):
        now = time.time()
        _seed_cached_stores(tmp_path, now)
        with patch("ccswap.paths.get_backup_root", return_value=tmp_path):
            cli._burn_command(
                [
                    "add-peer",
                    "neon",
                    "--provider",
                    "agy",
                    "--instance",
                    "antigravity",
                    "--model",
                    "gemini-4-neon",
                    "--option",
                    "thought_level=high",
                ]
            )
            cli._burn_command(
                [
                    "add-peer",
                    "codex",
                    "--provider",
                    "codex",
                    "--instance",
                    "codex",
                    "--model",
                    "gpt-6.3-astra",
                    "--option",
                    "reasoningEffort=high",
                ]
            )
            capsys.readouterr()

            cli._burn_command(["list-peers", "--json"])
            listed = json.loads(capsys.readouterr().out)
            assert [p["id"] for p in listed["peers"]] == ["neon", "codex"]

            set_setting(tmp_path, "burn.enabled", "true")
            set_setting(tmp_path, "burn.homePeer", "codex")

            # Status works even when t3Sync is disabled (R12)
            cli._burn_command(["status", "--cached", "--json"])
            status = json.loads(capsys.readouterr().out)
            assert status["enabled"] is True
            assert status["t3Sync"] is False
            assert status["decision"]["primary"] == "neon"
            assert status["decision"]["fallback"] == "codex"
            assert all("burnablePct" in p for p in status["decision"]["peers"])
            assert all("projectedUnusedPct" not in p for p in status["decision"]["peers"])

            # Human status shows reset time and burnable headroom (not projected unused)
            cli._burn_command(["status", "--cached"])
            human = capsys.readouterr().out
            assert "resets" in human and "burnable" in human
            assert "unused~" not in human

            # Remove peer works and rejects unknown peer
            cli._burn_command(["remove-peer", "neon", "--json"])
            removed = json.loads(capsys.readouterr().out)
            assert removed == {"removed": "neon", "count": 1}
            assert len(load_burn_settings(tmp_path).peers) == 1

    def test_sync_dry_run_and_clear_override(self, tmp_path: Path, capsys):
        now = time.time()
        _seed_cached_stores(tmp_path, now)
        t3_file = tmp_path / "t3_settings.json"
        t3_file.write_text(
            json.dumps(
                {
                    "defaultModelSelection": {
                        "instanceId": "codex",
                        "model": "gpt-6.3-astra",
                        "options": [{"id": "reasoningEffort", "value": "high"}],
                    },
                    "providerInstances": {
                        "antigravity": {"driver": "antigravity", "enabled": True},
                        "codex": {"driver": "codex", "enabled": True},
                    },
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        with patch("ccswap.paths.get_backup_root", return_value=tmp_path):
            cli._burn_command(
                [
                    "add-peer", "neon", "--provider", "agy", "--instance", "antigravity",
                    "--model", "gemini-4-neon", "--option", "thought_level=high",
                ]
            )
            cli._burn_command(
                [
                    "add-peer", "codex", "--provider", "codex", "--instance", "codex",
                    "--model", "gpt-6.3-astra", "--option", "reasoningEffort=high",
                ]
            )
            set_setting(tmp_path, "burn.enabled", "true")
            set_setting(tmp_path, "burn.t3Sync", "true")
            set_setting(tmp_path, "burn.t3SettingsPath", str(t3_file))
            capsys.readouterr()

            # Dry run reports planned diff without mutating T3 settings
            cli._burn_command(["sync", "--dry-run", "--cached", "--json"])
            dry = json.loads(capsys.readouterr().out)
            assert dry["status"] == "dry-run"
            assert dry["wrote"] is False
            assert dry["plannedDefault"]["instanceId"] == "antigravity"
            assert json.loads(t3_file.read_text(encoding="utf-8"))["defaultModelSelection"]["instanceId"] == "codex"

            # Real sync writes T3 settings and exposes burnablePct in sync JSON
            cli._burn_command(["sync", "--cached", "--json"])
            real = json.loads(capsys.readouterr().out)
            assert real["status"] == "synced"
            assert real["wrote"] is True
            assert all("burnablePct" in p for p in real["decision"]["peers"])
            assert json.loads(t3_file.read_text(encoding="utf-8"))["defaultModelSelection"]["instanceId"] == "antigravity"

            # clear-override resets pause state
            save_burn_state(
                tmp_path,
                BurnState(
                    active_peer="neon",
                    manual_override_until=now + 7200,
                    manual_override_observed_set=True,
                ),
            )
            cli._burn_command(["clear-override", "--json"])
            assert json.loads(capsys.readouterr().out) == {"cleared": True}
            assert load_burn_state(tmp_path).manual_override_until is None
            assert load_burn_state(tmp_path).manual_override_observed_set is False
