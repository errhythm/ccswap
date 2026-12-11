"""Tests for ``--json`` structured output (issue #63)."""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from ccswap import oauth
from ccswap.exceptions import ConfigError, SwitchError
from ccswap.json_output import (
    SCHEMA_VERSION,
    USAGE_NO_CREDENTIALS,
    USAGE_TOKEN_EXPIRED,
    account_row,
    error_envelope,
    usage_fields,
    usage_to_json,
)
from ccswap.credentials import ActiveCredentials
from ccswap.models import Platform
from ccswap.switcher import ClaudeAccountSwitcher


# --------------------------------------------------------------------------- #
# Serialization helpers
# --------------------------------------------------------------------------- #
class TestJsonHelpers:
    def test_usage_to_json_projects_codex_weekly_and_reset_credits(self):
        out = usage_to_json(
            {
                "weekly": {"pct": 42.0},
                "reset_credits": {
                    "available": 3,
                    "expires_at": "2026-07-20T12:00:00Z",
                },
                "credits": {
                    "has_credits": True,
                    "unlimited": False,
                    "balance": 2500.0,
                },
                "credit_allowance": {
                    "remaining": 4678.45,
                    "limit": 5000.0,
                    "pct": 6.0,
                    "resets_at": "2026-10-01T00:00:00Z",
                },
            }
        )

        assert out == {
            "weekly": {"pct": 42.0},
            "resetCredits": {
                "available": 3,
                "earliestExpiresAt": "2026-07-20T12:00:00Z",
            },
            "credits": {
                "hasCredits": True,
                "unlimited": False,
                "balance": 2500.0,
            },
            "creditAllowance": {
                "remaining": 4678.45,
                "limit": 5000.0,
                "pct": 6.0,
                "resetsAt": "2026-10-01T00:00:00Z",
            },
        }

    def test_usage_to_json_maps_keys_and_preserves_raw_reset(self):
        resets_at = (datetime.now(timezone.utc) + timedelta(hours=4, seconds=30)).isoformat()
        countdown, clock = oauth.format_reset(resets_at)
        usage = {
            "five_hour": {"pct": 25.0, "resets_at": resets_at,
                          "countdown": "4h", "clock": "02:00"},
            "seven_day": {"pct": 16.0},
            "spend": {"used": 12.5, "limit": 300.0, "pct": 4.0, "currency": "USD",
                      "resets_at": resets_at},
        }
        out = usage_to_json(usage)
        assert out["fiveHour"] == {
            "pct": 25.0, "resetsAt": resets_at,
            "countdown": countdown, "clock": clock,
        }
        # seven_day had no reset → only pct, camelCased key
        assert out["sevenDay"] == {"pct": 16.0}
        assert out["spend"]["used"] == 12.5
        assert out["spend"]["resetsAt"] == resets_at

    def test_usage_to_json_projects_scoped_windows(self):
        resets_at = (datetime.now(timezone.utc) + timedelta(hours=3, seconds=30)).isoformat()
        countdown, clock = oauth.format_reset(resets_at)
        usage = {
            "five_hour": {"pct": 7.0},
            "scoped": [
                {"name": "Fable", "pct": 100.0, "resets_at": resets_at,
                 "countdown": "3h", "clock": "21:59"},
            ],
        }
        out = usage_to_json(usage)
        assert out["scoped"] == [
            {"name": "Fable", "pct": 100.0, "resetsAt": resets_at,
             "countdown": countdown, "clock": clock},
        ]

    def test_usage_to_json_recomputes_countdown_from_resets_at(self):
        # A measurement served from the store hours after its fetch still
        # carries the countdown frozen at fetch time; the JSON projection must
        # derive the live value from resets_at, same as the human view.
        resets_at = (datetime.now(timezone.utc) + timedelta(hours=2, minutes=30)).isoformat()
        usage = {"seven_day": {"pct": 62.0, "resets_at": resets_at,
                               "countdown": "17h 0m", "clock": "stale-clock"}}
        out = usage_to_json(usage)
        assert out["sevenDay"]["countdown"].startswith("2h")
        assert out["sevenDay"]["clock"] != "stale-clock"

    def test_usage_to_json_falls_back_to_cached_strings_without_resets_at(self):
        # Entries persisted by older versions have no resets_at — the
        # fetch-time strings are the best available then.
        usage = {"seven_day": {"pct": 62.0, "countdown": "17h 0m", "clock": "15:59"}}
        out = usage_to_json(usage)
        assert out["sevenDay"] == {"pct": 62.0, "countdown": "17h 0m", "clock": "15:59"}

    def test_usage_to_json_falls_back_on_unparseable_resets_at(self):
        usage = {"seven_day": {"pct": 62.0, "resets_at": "not-a-date",
                               "countdown": "17h 0m", "clock": "15:59"}}
        out = usage_to_json(usage)
        assert out["sevenDay"]["countdown"] == "17h 0m"
        assert out["sevenDay"]["clock"] == "15:59"

    def test_usage_to_json_recomputes_spend_strings(self):
        resets_at = (datetime.now(timezone.utc) + timedelta(hours=2, seconds=30)).isoformat()
        countdown, clock = oauth.format_reset(resets_at)
        usage = {"spend": {"used": 1.0, "limit": 10.0, "pct": 10.0, "currency": "USD",
                           "resets_at": resets_at,
                           "countdown": "stale", "clock": "stale-clock"}}
        out = usage_to_json(usage)
        assert out["spend"]["countdown"] == countdown
        assert out["spend"]["clock"] == clock

    def test_usage_to_json_adds_pace_fields_when_fetched_at_given(self):
        # 1 day elapsed of the week, 50% used -> far ahead of the ~14% expected.
        now = 1_700_000_000.0
        resets_at = (datetime.fromtimestamp(now, tz=timezone.utc) + timedelta(days=6)).isoformat()
        usage = {"seven_day": {"pct": 50.0, "resets_at": resets_at}}
        out = usage_to_json(usage, fetched_at=now)
        assert out["sevenDay"]["aheadOfPace"] is True
        assert out["sevenDay"]["expectedPct"] == pytest.approx(14.3, abs=0.1)
        assert "projectedExhaustionAt" in out["sevenDay"]
        assert out["sevenDay"]["willLastToReset"] is False  # 50% after 1/7 of the week won't last

    def test_usage_to_json_pace_fields_on_scoped_windows(self):
        now = 1_700_000_000.0
        resets_at = (datetime.fromtimestamp(now, tz=timezone.utc) + timedelta(days=6)).isoformat()
        usage = {"scoped": [{"name": "Fable", "pct": 50.0, "resets_at": resets_at}]}
        out = usage_to_json(usage, fetched_at=now)
        assert out["scoped"][0]["aheadOfPace"] is True

    def test_usage_to_json_unknown_antigravity_window_has_no_weekly_pace(self):
        now = 1_700_000_000.0
        resets_at = (datetime.fromtimestamp(now, tz=timezone.utc) + timedelta(hours=2)).isoformat()
        usage = {"scoped": [{"name": "Gemini · daily", "window": "daily", "pct": 90.0, "resets_at": resets_at}]}
        out = usage_to_json(usage, fetched_at=now)["scoped"][0]
        assert out["window"] == "daily" and "aheadOfPace" not in out

    def test_usage_to_json_pace_fields_on_codex_weekly_window(self):
        # Codex's canonical `weekly` window is the same 7-day cadence as
        # Claude's seven_day, so it gets the same pace treatment.
        now = 1_700_000_000.0
        resets_at = (datetime.fromtimestamp(now, tz=timezone.utc) + timedelta(days=6)).isoformat()
        usage = {"weekly": {"pct": 50.0, "resets_at": resets_at}}
        out = usage_to_json(usage, fetched_at=now)
        assert out["weekly"]["aheadOfPace"] is True
        assert out["weekly"]["expectedPct"] == pytest.approx(14.3, abs=0.1)

    def test_usage_to_json_five_hour_never_gets_pace_fields(self):
        now = 1_700_000_000.0
        resets_at = (datetime.fromtimestamp(now, tz=timezone.utc) + timedelta(hours=4)).isoformat()
        usage = {"five_hour": {"pct": 90.0, "resets_at": resets_at}}
        out = usage_to_json(usage, fetched_at=now)
        assert "aheadOfPace" not in out["fiveHour"]
        assert "expectedPct" not in out["fiveHour"]

    def test_usage_to_json_no_pace_fields_without_fetched_at(self):
        usage = {"seven_day": {"pct": 50.0, "resets_at":
                                (datetime.now(timezone.utc) + timedelta(days=6)).isoformat()}}
        out = usage_to_json(usage)
        assert "aheadOfPace" not in out["sevenDay"]

    def test_usage_to_json_no_pace_fields_within_suppression_window(self):
        now = 1_700_000_000.0
        resets_at = (datetime.fromtimestamp(now, tz=timezone.utc) + timedelta(days=7, hours=-1)).isoformat()
        usage = {"seven_day": {"pct": 50.0, "resets_at": resets_at}}
        out = usage_to_json(usage, fetched_at=now)
        assert "aheadOfPace" not in out["sevenDay"]

    def test_usage_fields_variants(self):
        from ccswap.json_output import (
            USAGE_KEYCHAIN_UNAVAILABLE,
            USAGE_NO_CREDENTIALS,
            USAGE_RELOGIN_REQUIRED,
            USAGE_TOKEN_EXPIRED,
        )

        assert usage_fields({"five_hour": {"pct": 1.0}})[0] == "ok"
        assert usage_fields({"five_hour": {"pct": 1.0}})[1] == {"fiveHour": {"pct": 1.0}}
        assert usage_fields(USAGE_NO_CREDENTIALS) == ("no_credentials", None)
        assert usage_fields("no credentials") == ("no_credentials", None)
        assert usage_fields(USAGE_TOKEN_EXPIRED) == ("token_expired", None)
        assert usage_fields(USAGE_KEYCHAIN_UNAVAILABLE) == ("keychain_unavailable", None)
        assert usage_fields(USAGE_RELOGIN_REQUIRED) == ("relogin_required", None)
        assert usage_fields(None) == ("unavailable", None)

    def test_error_envelope_shape(self):
        env = error_envelope(SwitchError("boom"))
        assert env == {
            "schemaVersion": SCHEMA_VERSION,
            "error": {"type": "SwitchError", "message": "boom"},
        }

    def test_account_row_includes_alias_when_set(self):
        from ccswap.json_output import account_row

        row = account_row(1, "a@x.com", "", "", True, None, alias="dev")
        assert row["alias"] == "dev"

    def test_account_row_omits_alias_when_unset(self):
        from ccswap.json_output import account_row

        row = account_row(1, "a@x.com", "", "", True, None)
        assert "alias" not in row

    def test_account_row_includes_login_expiry_when_known(self):
        from ccswap.json_output import account_row

        row = account_row(
            1, "a@x.com", "", "", True, None, login_expires_at="2026-10-08T01:06:36Z"
        )
        assert row["loginExpiresAt"] == "2026-10-08T01:06:36Z"

    def test_account_row_omits_login_expiry_when_unknown(self):
        from ccswap.json_output import account_row

        assert "loginExpiresAt" not in account_row(1, "a@x.com", "", "", True, None)


# --------------------------------------------------------------------------- #
# --list --json
# --------------------------------------------------------------------------- #
class TestListJson:
    def test_empty_list_no_prompt(self, temp_home: Path):
        """No accounts in JSON mode returns an empty payload — never prompts."""
        switcher = ClaudeAccountSwitcher()
        with patch.object(switcher, "_first_run_setup") as first_run, \
             patch("builtins.input") as fake_input:
            payload = switcher.list_accounts(json_output=True)
        first_run.assert_not_called()
        fake_input.assert_not_called()
        assert payload == {
            "schemaVersion": SCHEMA_VERSION,
            "activeAccountNumber": None,
            "accounts": [],
        }

    def test_list_payload(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict, capsys,
    ):
        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        active_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-active"}})
        backup_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-backup"}})
        usage = {
            "five_hour": {"pct": 10.0, "resets_at": "2026-01-01T00:00:00Z",
                          "countdown": "1h", "clock": "01:00"},
        }

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        with patch.object(switcher, "_read_active_credentials",
                          return_value=ActiveCredentials(active_creds, False)), \
             patch.object(switcher, "_read_account_credentials", return_value=backup_creds), \
             patch("ccswap.oauth.try_fetch_usage_for_account", return_value=oauth.UsageOutcome(usage)):
            payload = switcher.list_accounts(json_output=True)

        # Method itself prints nothing — the CLI serializes.
        assert capsys.readouterr().out == ""
        assert payload["schemaVersion"] == SCHEMA_VERSION
        assert payload["activeAccountNumber"] == 1  # live-resolved active slot
        acct1 = next(a for a in payload["accounts"] if a["number"] == 1)
        assert acct1["active"] is True
        assert acct1["usageStatus"] == "ok"
        assert acct1["usage"]["fiveHour"]["resetsAt"] == "2026-01-01T00:00:00Z"

    def test_list_payload_includes_alias(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict,
    ):
        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        sample_sequence_data["accounts"]["1"]["alias"] = "dev"
        active_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-active"}})

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        with patch.object(switcher, "_read_active_credentials",
                          return_value=ActiveCredentials(active_creds, False)), \
             patch.object(switcher, "_read_account_credentials", return_value=""), \
             patch("ccswap.oauth.try_fetch_usage_for_account", return_value=oauth.UsageOutcome(None)):
            payload = switcher.list_accounts(json_output=True)

        by_num = {a["number"]: a for a in payload["accounts"]}
        assert by_num[1]["alias"] == "dev"
        assert "alias" not in by_num[2]

    def test_list_payload_reports_login_expiry_from_the_stored_credential(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict,
    ):
        """``loginExpiresAt`` comes from ``refreshTokenExpiresAt`` on each slot's own
        credential, and is absent for a login that never recorded one."""
        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        active_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-active"}})
        backup_creds = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-backup", "refreshTokenExpiresAt": 1791421596865,
        }})

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        with patch.object(switcher, "_read_active_credentials",
                          return_value=ActiveCredentials(active_creds, False)), \
             patch.object(switcher, "_read_account_credentials", return_value=backup_creds), \
             patch("ccswap.oauth.try_fetch_usage_for_account", return_value=oauth.UsageOutcome(None)):
            payload = switcher.list_accounts(json_output=True)

        by_num = {a["number"]: a for a in payload["accounts"]}
        assert "loginExpiresAt" not in by_num[1]
        assert by_num[2]["loginExpiresAt"] == "2026-10-08T01:06:36Z"

    def test_usage_status_no_credentials_and_unavailable(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict,
    ):
        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        active_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-active"}})

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        # Account 1 active with creds but the fetch fails (None → unavailable);
        # account 2 has no backup creds (→ no_credentials).
        with patch.object(switcher, "_read_active_credentials",
                          return_value=ActiveCredentials(active_creds, False)), \
             patch.object(switcher, "_read_account_credentials", return_value=""), \
             patch("ccswap.oauth.try_fetch_usage_for_account", return_value=oauth.UsageOutcome(None)):
            payload = switcher.list_accounts(json_output=True)

        by_num = {a["number"]: a for a in payload["accounts"]}
        assert by_num[1]["usageStatus"] == "unavailable"
        assert by_num[1]["usage"] is None
        assert by_num[2]["usageStatus"] == "no_credentials"

    @pytest.mark.parametrize(
        "age_s,expected_status", [(100.0, "ok"), (400.0, "ok"), (4000.0, "unavailable")]
    )
    def test_stale_usage_is_decision_gated_in_json(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict, age_s: float, expected_status: str,
    ):
        """JSON serves last-good only while decision-grade.

        With the refetch failing, staleness past STALE_OK_S is deliberate
        (stale-on-error) and stays decision-grade — but a script keying on
        usageStatus == "ok" must never act on arbitrarily old data: past
        TRUST_MAX_AGE_S the row reports unavailable even though the human
        view still shows the last-seen numbers with age.
        """
        import time as time_mod

        from ccswap.usage_store import FetchRecord, UsageStore

        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        active_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-active"}})

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        backdated = UsageStore(
            switcher.backup_dir / "cache", clock=lambda: time_mod.time() - age_s
        )
        backdated.record(
            {"1": FetchRecord(usage={"five_hour": {"pct": 25.0}})},
            {"1": ("test@example.com", "")},
        )

        # The stale entry is due for a refetch, but the fetch fails — the
        # store keeps serving the old measurement.
        with patch.object(switcher, "_read_active_credentials",
                          return_value=ActiveCredentials(active_creds, False)), \
             patch.object(switcher, "_read_account_credentials", return_value=""), \
             patch("ccswap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome(None, error="timeout")):
            payload = switcher.list_accounts(json_output=True)

        row = next(a for a in payload["accounts"] if a["number"] == 1)
        assert row["usageStatus"] == expected_status
        if expected_status == "ok":
            assert row["usage"]["fiveHour"]["pct"] == 25.0
            assert row["usageAgeSeconds"] >= age_s
            assert "lastGoodUsage" not in row
        else:
            assert row["usage"] is None
            assert "usageFetchedAt" not in row
            assert row["lastGoodUsage"]["fiveHour"]["pct"] == 25.0
            assert row["lastGoodAgeSeconds"] >= age_s
            assert row["lastGoodFetchedAt"].endswith("Z")
            # The failed refetch is why the row is unavailable, so it says so.
            assert row["usageError"] == "timeout"
            assert row["usageRetryAt"].endswith("Z")


# --------------------------------------------------------------------------- #
# --status --json
# --------------------------------------------------------------------------- #
class TestStatusJson:
    def test_status_no_active(self, temp_home: Path):
        switcher = ClaudeAccountSwitcher()
        assert switcher.status(json_output=True) == {
            "schemaVersion": SCHEMA_VERSION,
            "active": None,
        }

    def test_status_unmanaged(self, temp_home: Path, mock_claude_config: Path):
        switcher = ClaudeAccountSwitcher()
        payload = switcher.status(json_output=True)
        assert payload["active"] == {"email": "test@example.com", "managed": False}

    def test_status_managed(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict, capsys,
    ):
        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        active_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-active"}})
        usage = {"five_hour": {"pct": 25.0, "resets_at": "2026-01-01T00:00:00Z",
                               "countdown": "1h", "clock": "01:00"}}

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        with patch.object(switcher, "_read_active_credentials",
                          return_value=ActiveCredentials(active_creds, False)), \
             patch("ccswap.oauth.try_fetch_usage_for_account", return_value=oauth.UsageOutcome(usage)):
            payload = switcher.status(json_output=True)

        assert capsys.readouterr().out == ""
        active = payload["active"]
        assert active["number"] == 1
        assert active["managed"] is True
        assert active["usageStatus"] == "ok"
        assert active["usage"]["fiveHour"]["resetsAt"] == "2026-01-01T00:00:00Z"
        assert payload["totalManagedAccounts"] == 2

    def test_status_managed_includes_display_grade_last_good(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict,
    ):
        import time as time_mod

        from ccswap.usage_store import UsageEntry

        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        active_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-active"}})
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)
        fetched_at = time_mod.time() - 4000
        entry = UsageEntry(
            last_good={"five_hour": {"pct": 25.0}},
            fetched_at=fetched_at,
            age_s=4000.0,
            last_error="http-429",
            backoff_until=time_mod.time() + 3600,
            next_poll_at=time_mod.time() + 3600,
            last_429_at=time_mod.time() - 60,
        )

        with patch.object(switcher, "_read_active_credentials",
                          return_value=ActiveCredentials(active_creds, False)), \
             patch.object(switcher, "_active_account_usage", return_value=(entry, None)):
            payload = switcher.status(json_output=True)

        active = payload["active"]
        assert active["usageStatus"] == "unavailable"
        assert active["usage"] is None
        assert active["lastGoodUsage"]["fiveHour"]["pct"] == 25.0
        assert active["lastGoodAgeSeconds"] == 4000.0
        assert active["usageError"] == "http-429"
        assert active["usageRetryAt"].endswith("Z")
        assert active["usageBackoffUntil"] == active["usageRetryAt"]
        assert active["usageNextPollAt"].endswith("Z")
        assert active["usageLast429At"].endswith("Z")

    def test_status_managed_includes_alias(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict,
    ):
        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        sample_sequence_data["accounts"]["1"]["alias"] = "dev"
        active_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-active"}})

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        with patch.object(switcher, "_read_active_credentials",
                          return_value=ActiveCredentials(active_creds, False)), \
             patch("ccswap.oauth.try_fetch_usage_for_account", return_value=oauth.UsageOutcome(None)):
            payload = switcher.status(json_output=True)

        assert payload["active"]["alias"] == "dev"


# --------------------------------------------------------------------------- #
# --switch / --switch-to --json
# --------------------------------------------------------------------------- #
def _two_account_stores(temp_home: Path, sample_sequence_data: dict):
    """Switcher with accounts 1 (active) & 2, backed by in-memory cred/config stores."""
    sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
    switcher = ClaudeAccountSwitcher()
    switcher._setup_directories()
    switcher.platform = Platform.LINUX
    switcher._write_json(switcher.sequence_file, sample_sequence_data)

    live_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-1", "refreshToken": "rt-1"}})
    (temp_home / ".claude" / ".credentials.json").write_text(live_creds)

    creds_store = {
        ("1", "test@example.com"): live_creds,
        ("2", "account2@example.com"): json.dumps(
            {"claudeAiOauth": {"accessToken": "sk-2", "refreshToken": "rt-2"}}
        ),
    }
    configs_store = {
        ("1", "test@example.com"): json.dumps(
            {"oauthAccount": {"emailAddress": "test@example.com", "accountUuid": "test-uuid-1234"}}
        ),
        ("2", "account2@example.com"): json.dumps(
            {"oauthAccount": {"emailAddress": "account2@example.com", "accountUuid": "uuid-2"}}
        ),
    }
    return switcher, creds_store, configs_store, {"creds": live_creds}


def _install_patches(switcher, creds_store, configs_store, live_state):
    patches = [
        patch.object(switcher, "_read_account_credentials",
                     side_effect=lambda n, e, **_kw: creds_store.get((str(n), e), "")),
        # The strict reader must answer from the same double: a caller that
        # asks absent-vs-unreadable would otherwise bypass it entirely and
        # read the real (empty) store.
        patch.object(switcher, "_read_account_credentials_ex",
                     side_effect=lambda n, e, **_kw: (creds_store.get((str(n), e), ""), False)),
        patch.object(switcher, "_write_account_credentials",
                     side_effect=lambda n, e, c: creds_store.__setitem__((str(n), e), c)),
        patch.object(switcher, "_read_account_config",
                     side_effect=lambda n, e: configs_store.get((str(n), e), "")),
        patch.object(switcher, "_write_account_config",
                     side_effect=lambda n, e, c: configs_store.__setitem__((str(n), e), c)),
        patch.object(switcher, "_read_credentials",
                     side_effect=lambda: live_state.get("creds", "")),
        patch.object(switcher, "_write_credentials",
                     side_effect=lambda c: live_state.__setitem__("creds", c)),
        # Don't make network calls from the (suppressed) post-switch usage path.
        patch("ccswap.oauth.try_fetch_usage_for_account", return_value=oauth.UsageOutcome(None)),
    ]
    for p in patches:
        p.start()
    return patches


class TestSwitchJson:
    def test_switch_to_result_no_leakage(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict, capsys,
    ):
        switcher, creds, configs, live = _two_account_stores(temp_home, sample_sequence_data)
        patches = _install_patches(switcher, creds, configs, live)
        try:
            result = switcher.switch_to("2", json_output=True)
        finally:
            for p in patches:
                p.stop()

        # No human output leaked onto stdout — the method only returns the dict.
        assert capsys.readouterr().out == ""
        assert result["switched"] is True
        assert result["strategy"] == "direct"
        assert result["reason"] == "switched"
        assert result["from"] == {"number": 1, "email": "test@example.com"}
        assert result["to"] == {"number": 2, "email": "account2@example.com"}
        assert result["warnings"] == []

    def test_switch_to_already_active_short_circuits(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict,
    ):
        """--switch-to onto the active account is a no-op: no mutation at all."""
        switcher, creds, configs, live = _two_account_stores(temp_home, sample_sequence_data)
        patches = _install_patches(switcher, creds, configs, live)
        try:
            with patch.object(switcher, "_perform_switch") as perform:
                result = switcher.switch_to("1", json_output=True)
        finally:
            for p in patches:
                p.stop()
        perform.assert_not_called()  # short-circuited before any write
        assert result["switched"] is False
        assert result["reason"] == "already-active"
        assert result["from"] == result["to"] == {"number": 1, "email": "test@example.com"}

    def test_switch_to_force_self_activation_reports_activated(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict, capsys,
    ):
        """--switch-to <current> --force rewrites creds from the stored backup:
        switched stays identity-based (false) but reason says 'activated'."""
        switcher, creds, configs, live = _two_account_stores(temp_home, sample_sequence_data)
        creds[("1", "test@example.com")] = json.dumps(
            {"claudeAiOauth": {"accessToken": "sk-imported-1", "refreshToken": "rt-imported-1"}}
        )
        patches = _install_patches(switcher, creds, configs, live)
        try:
            result = switcher.switch_to("1", json_output=True, force=True)
        finally:
            for p in patches:
                p.stop()

        assert capsys.readouterr().out == ""
        assert result["switched"] is False
        assert result["reason"] == "activated"
        assert result["from"] == result["to"] == {"number": 1, "email": "test@example.com"}
        assert result["message"].startswith("Activated Account-1")
        # The live login was really rewritten from the stored backup.
        assert json.loads(live["creds"])["claudeAiOauth"]["accessToken"] == "sk-imported-1"

    def test_switch_to_force_cross_slot_reports_switched(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict, capsys,
    ):
        """A cross-slot force is a real switch; reason reports the outcome,
        not the skipped-backup mechanism."""
        switcher, creds, configs, live = _two_account_stores(temp_home, sample_sequence_data)
        slot1_before = creds[("1", "test@example.com")]
        patches = _install_patches(switcher, creds, configs, live)
        try:
            result = switcher.switch_to("2", json_output=True, force=True)
        finally:
            for p in patches:
                p.stop()

        assert capsys.readouterr().out == ""
        assert result["switched"] is True
        assert result["reason"] == "switched"
        assert result["from"] == {"number": 1, "email": "test@example.com"}
        assert result["to"] == {"number": 2, "email": "account2@example.com"}
        # Backup-current was skipped: slot 1's stored creds are untouched.
        assert creds[("1", "test@example.com")] == slot1_before

    def test_noop_from_equals_to(
        self, temp_home: Path, mock_claude_config: Path,
    ):
        """Every switched:false payload reports from == to (the current account)."""
        single = {
            "activeAccountNumber": 1,
            "lastUpdated": "2024-01-01T00:00:00Z",
            "sequence": [1],
            "accounts": {"1": {"email": "test@example.com", "uuid": "u1",
                               "added": "2024-01-01T00:00:00Z"}},
        }
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, single)
        result = switcher.switch(json_output=True)
        assert result["switched"] is False
        assert result["from"] == result["to"] == {"number": 1, "email": "test@example.com"}

    def test_switch_to_from_unmanaged_account(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict,
    ):
        """Current live account unmanaged → --switch-to proceeds, from.number is null."""
        # Managed accounts use other emails; the live account (test@example.com)
        # is not among them.
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher.platform = Platform.LINUX
        switcher._write_json(switcher.sequence_file, sample_sequence_data)
        live_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-x"}})
        (temp_home / ".claude" / ".credentials.json").write_text(live_creds)
        creds = {("2", "account2@example.com"): json.dumps(
            {"claudeAiOauth": {"accessToken": "sk-2"}})}
        configs = {("2", "account2@example.com"): json.dumps(
            {"oauthAccount": {"emailAddress": "account2@example.com", "accountUuid": "uuid-2"}})}
        patches = _install_patches(switcher, creds, configs, {"creds": live_creds})
        try:
            result = switcher.switch_to("2", json_output=True)
        finally:
            for p in patches:
                p.stop()
        assert result["switched"] is True
        assert result["from"] == {"number": None, "email": "test@example.com"}
        assert result["to"]["number"] == 2

    def test_switch_to_ambiguous_email_raises(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data_with_org: dict,
    ):
        """Ambiguous email in JSON mode raises (no interactive prompt)."""
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data_with_org)
        with patch("builtins.input") as fake_input:
            with pytest.raises(ConfigError, match="ambiguous"):
                switcher.switch_to("user@example.com", json_output=True)
        fake_input.assert_not_called()

    def test_switch_only_one_account(
        self, temp_home: Path, mock_claude_config: Path,
    ):
        single = {
            "activeAccountNumber": 1,
            "lastUpdated": "2024-01-01T00:00:00Z",
            "sequence": [1],
            "accounts": {"1": {"email": "test@example.com", "uuid": "u1",
                               "added": "2024-01-01T00:00:00Z"}},
        }
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, single)
        result = switcher.switch(json_output=True)
        assert result["switched"] is False
        assert result["reason"] == "only-one-account"

    def test_switch_unmanaged_account_is_noop_without_add(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict,
    ):
        """Plain --switch from an unmanaged account: structured no-op, no auto-add."""
        # Live account (test@example.com) not in the managed set.
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)
        with patch.object(switcher, "add_account") as add:
            result = switcher.switch(json_output=True)
        add.assert_not_called()
        assert result["switched"] is False
        assert result["reason"] == "unmanaged-account"
        assert result["from"] == {"number": None, "email": "test@example.com"}


class TestAccountRowFailure:
    """The additive ``usageError``/``usageRetryAt`` fields on --list rows."""

    def test_unavailable_row_names_its_failure_and_retry(self):
        row = account_row(
            2, "b@example.com", "", "", False, None,
            last_error="http-429", backoff_until=1_800_000_000.0,
        )
        assert row["usageStatus"] == "unavailable"
        assert row["usageError"] == "http-429"
        assert row["usageRetryAt"] == "2027-01-15T08:00:00Z"

    def test_lapsed_backoff_leaves_only_the_error(self):
        row = account_row(2, "b@example.com", "", "", False, None, last_error="timeout")
        assert row["usageError"] == "timeout"
        assert "usageRetryAt" not in row

    def test_no_failure_adds_nothing(self):
        row = account_row(2, "b@example.com", "", "", False, None)
        assert "usageError" not in row
        assert "usageRetryAt" not in row

    @pytest.mark.parametrize(
        "entry", [{"five_hour": {"pct": 5.0}}, USAGE_TOKEN_EXPIRED, USAGE_NO_CREDENTIALS]
    )
    def test_explained_rows_do_not_repeat_an_old_failure(self, entry):
        """A served measurement or a sentinel already says what the row is;
        a failure left over from an earlier pass would only contradict it."""
        row = account_row(
            2, "b@example.com", "", "", False, entry,
            usage_fetched_at=1_800_000_000.0,
            last_error="http-429", backoff_until=1_800_000_000.0,
        )
        assert "usageError" not in row
        assert "usageRetryAt" not in row


class TestAccountRowSchedule:
    """#22: the additive refresh-schedule fields, on every usageStatus."""

    def test_ok_row_carries_the_schedule(self):
        row = account_row(
            2, "b@example.com", "", "", False, {"five_hour": {"pct": 5.0}},
            usage_fetched_at=1_800_000_000.0,
            next_poll_at=1_800_000_600.0, last_429_at=1_799_999_000.0,
        )
        assert row["usageStatus"] == "ok"
        assert row["usageNextPollAt"] == "2027-01-15T08:10:00Z"
        assert row["usageLast429At"] == "2027-01-15T07:43:20Z"
        assert "usageBackoffUntil" not in row

    def test_backoff_matches_retry_at(self):
        row = account_row(
            2, "b@example.com", "", "", False, None,
            last_error="http-429", backoff_until=1_800_000_000.0,
        )
        assert row["usageBackoffUntil"] == row["usageRetryAt"]

    def test_no_schedule_adds_nothing(self):
        row = account_row(2, "b@example.com", "", "", False, None)
        assert not {"usageNextPollAt", "usageLast429At", "usageBackoffUntil"} & row.keys()

    def test_list_payload_passes_the_entry_schedule(self, temp_home: Path):
        from ccswap.usage_store import UsageEntry

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        now = switcher._usage_store.clock()
        entry = UsageEntry(
            next_poll_at=now + 600, last_429_at=now - 60,
            last_error="http-429", backoff_until=now + 300,
        )
        payload = switcher._build_list_payload(
            [(1, "a@example.com", "", "", True, "", "")], {"1": entry},
        )
        row = payload["accounts"][0]
        assert row["usageNextPollAt"].endswith("Z")
        assert row["usageLast429At"].endswith("Z")
        assert row["usageBackoffUntil"] == row["usageRetryAt"]


class TestAccountRowDisabled:
    """The additive ``disabled`` field on --list rows."""

    def test_disabled_true_included(self):
        row = account_row(2, "b@example.com", "", "", False, None, disabled=True)
        assert row["disabled"] is True

    def test_disabled_absent_by_default(self):
        row = account_row(1, "a@example.com", "", "", False, None)
        assert "disabled" not in row


class TestUsageFromJson:
    """``list --json`` usage read back into the internal dict (import-usage)."""

    INTERNAL = {
        "five_hour": {"pct": 12.0, "resets_at": "2099-01-01T05:00:00+00:00"},
        "seven_day": {"pct": 40.0, "resets_at": "2099-01-07T00:00:00+00:00"},
        "spend": {"used": 5.0, "limit": 50.0, "pct": 10.0, "currency": "USD",
                  "resets_at": "2099-02-01T00:00:00+00:00"},
        "scoped": [{"name": "Fable", "pct": 30.0,
                    "resets_at": "2099-01-07T00:00:00+00:00"}],
    }

    def test_round_trips_what_the_api_measured(self):
        import time

        from ccswap.json_output import usage_from_json, usage_to_json

        back = usage_from_json(usage_to_json(self.INTERNAL, fetched_at=time.time()))
        # Pace fields are dropped; countdown/clock are rebuilt from resets_at,
        # the way a fresh fetch writes them.
        windows = (back["five_hour"], back["seven_day"], back["spend"], back["scoped"][0])
        for window in windows:
            assert window.pop("countdown") and window.pop("clock")
        assert back == self.INTERNAL

    def test_header_probe_reading_keeps_its_source_and_rejection(self):
        """An imported setup-token reading must still read as partial or
        refused on the other machine, not as a healthy endpoint reading."""
        from ccswap.json_output import usage_from_json, usage_to_json

        internal = {
            "five_hour": {"pct": 5.0},
            "rejected": {"retry_after_s": 60.0,
                         "resets_at": "2099-01-01T05:00:00+00:00"},
            "source": oauth.USAGE_SOURCE_HEADERS,
        }
        exported = usage_to_json(internal)
        assert exported["source"] == "headers"
        assert exported["rejected"] == {
            "retryAfterS": 60.0, "resetsAt": "2099-01-01T05:00:00+00:00",
        }
        back = usage_from_json(exported)
        back["five_hour"].pop("countdown", None)
        back["five_hour"].pop("clock", None)
        assert back == internal
        assert oauth.account_headroom(back) == 0.0
        partial = usage_from_json({"fiveHour": {"pct": 5}, "source": "headers"})
        assert oauth.account_headroom(partial) is None

    def test_a_spent_fable_row_keeps_its_probe_pause(self):
        """Without it the importing machine would ask Fable again on its
        next poll, where the reading's own machine does not."""
        from ccswap.json_output import usage_from_json, usage_to_json

        internal = {
            "seven_day": {"pct": 40.0},
            "scoped": [{
                "name": "Fable", "pct": 100.0,
                "resets_at": "2099-01-01T05:00:00+00:00",
                "probe_after": "2099-01-01T04:00:00+00:00",
            }],
            "source": oauth.USAGE_SOURCE_HEADERS,
        }
        exported = usage_to_json(internal)
        assert exported["scoped"][0]["probeAfter"] == "2099-01-01T04:00:00+00:00"
        back = usage_from_json(exported)
        assert back["scoped"][0]["probe_after"] == "2099-01-01T04:00:00+00:00"
        # A row with room carries no such field.
        assert "probeAfter" not in usage_to_json(
            {"scoped": [{"name": "Fable", "pct": 40.0}]}
        )["scoped"][0]

    @pytest.mark.parametrize("bad", [5, "soon", ""])
    def test_an_unreadable_probe_pause_is_refused(self, bad):
        from ccswap.json_output import usage_from_json

        with pytest.raises(ValueError, match="probeAfter"):
            usage_from_json(
                {"scoped": [{"name": "Fable", "pct": 100, "probeAfter": bad}]}
            )

    def test_a_window_without_a_reset_keeps_its_pct(self):
        from ccswap.json_output import usage_from_json

        assert usage_from_json({"fiveHour": {"pct": 3}}) == {"five_hour": {"pct": 3.0}}

    @pytest.mark.parametrize("window, key, other", [
        ("five_hour", "fiveHour", "seven_day"), ("seven_day", "sevenDay", "five_hour"),
    ])
    @pytest.mark.parametrize("resets_at", [None, "2099-01-01T05:00:00+00:00"])
    def test_a_window_without_a_figure_round_trips(self, window, key, other, resets_at):
        # ``list --json`` emits ``"pct": null`` for a window reported without a
        # utilization figure; ``cswap import-usage`` must read that document back.
        import time

        from ccswap.json_output import usage_from_json, usage_to_json

        internal = {
            window: {"pct": None},
            other: {"pct": 40.0, "resets_at": "2099-01-07T00:00:00+00:00"},
        }
        if resets_at:
            internal[window]["resets_at"] = resets_at
        exported = usage_to_json(internal, fetched_at=time.time())
        assert exported[key]["pct"] is None
        back = usage_from_json(exported)
        for entry in back.values():
            entry.pop("countdown", None)
            entry.pop("clock", None)
        assert back == internal

    @pytest.mark.parametrize("usage", [
        None,
        {},
        {"fiveHour": {"pct": "12"}},
        {"fiveHour": {"pct": -1}},
        {"fiveHour": {"pct": float("nan")}},
        {"fiveHour": {"pct": True}},
        {"fiveHour": {}},
        {"fiveHour": {"pct": None, "resetsAt": "next tuesday"}},
        {"spend": {"pct": None, "used": 1, "limit": 2, "currency": "USD"}},
        {"scoped": [{"name": "Fable", "pct": None}]},
        # a header probe never reports a window without a figure
        {"fiveHour": {"pct": None}, "sevenDay": {"pct": 5}, "source": "headers"},
        {"sevenDay": {"pct": 1, "resetsAt": "next tuesday"}},
        {"spend": {"pct": 1, "used": 1, "currency": "USD"}},
        {"scoped": [{"pct": 1}]},
        {"scoped": {"name": "Fable", "pct": 1}},
        {"source": "headers"},
        {"rejected": "yes"},
        {"rejected": {"retryAfterS": "30"}},
    ])
    def test_malformed_usage_is_refused(self, usage):
        from ccswap.json_output import usage_from_json

        with pytest.raises(ValueError):
            usage_from_json(usage)


def test_scoped_five_hour_window_carries_window_and_no_pace():
    from ccswap.json_output import usage_to_json

    usage = {"scoped": [
        {"name": "Gemini · 5h", "window": "5h", "pct": 90.0, "resets_at": "2027-01-15T13:00:00Z"},
        {"name": "Gemini · weekly", "window": "weekly", "pct": 90.0,
         "resets_at": "2027-01-18T08:00:00Z"},
    ]}
    out = usage_to_json(usage, fetched_at=1_800_000_000.0)["scoped"]
    assert out[0]["window"] == "5h" and "expectedPct" not in out[0]
    assert out[1]["window"] == "weekly" and "expectedPct" in out[1]


class TestUsageWindows:
    def test_claude_five_hour_weekly_and_model(self):
        from ccswap.json_output import usage_windows

        usage = {
            "five_hour": {"pct": 19.0, "resets_at": "2026-11-18T12:00:00Z"},
            "seven_day": {"pct": 40.0, "resets_at": "2026-11-23T12:00:00Z"},
            "scoped": [{"name": "Fable", "pct": 63.0}],
        }
        w = {x["id"]: x for x in usage_windows(usage)}
        assert w["5h"]["pct"] == 19.0 and w["5h"]["durationS"] == 18000
        assert w["5h"]["scope"] is None and w["5h"]["resetsAt"] == "2026-11-18T12:00:00Z"
        assert w["7d"]["durationS"] == 604800
        assert w["model:Fable"]["scope"] == {"model": "Fable"}
        assert w["model:Fable"]["label"] == "Fable" and w["model:Fable"]["durationS"] == 604800

    def test_claude_null_pct_survives(self):
        from ccswap.json_output import usage_windows

        (win,) = usage_windows({"five_hour": {"pct": None}})
        assert win["pct"] is None

    def test_codex_weekly_only(self):
        from ccswap.json_output import usage_windows

        (win,) = usage_windows({"weekly": {"pct": 5.0}})
        assert (win["id"], win["label"], win["durationS"]) == ("weekly", "Weekly", 604800)

    def test_codex_five_hour_and_weekly(self):
        from ccswap.json_output import usage_windows

        ids = [x["id"] for x in usage_windows(
            {"five_hour": {"pct": 1.0}, "weekly": {"pct": 2.0}})]
        assert ids == ["5h", "weekly"]

    def test_agy_buckets_keep_group_and_bucket(self):
        from ccswap.json_output import usage_windows

        usage = {"scoped": [
            {"name": "Pro · 5h", "group": "Pro", "bucket_id": "b1", "bucket_name": "Flash",
             "window": "5h", "pct": 12.0, "resets_at": "2026-11-18T12:00:00Z"},
            {"name": "Pro · weekly", "group": "Pro", "bucket_id": "b1", "bucket_name": "Flash",
             "window": "weekly", "pct": 30.0, "resets_at": "2026-11-23T12:00:00Z"},
        ]}
        five, week = usage_windows(usage)
        assert five["id"] == "Pro/b1/5h" and five["label"] == "Pro · 5h"
        assert five["scope"] == {"group": "Pro", "bucket": "Flash"}
        assert five["durationS"] == 18000 and "expectedPct" not in five
        assert week["id"] == "Pro/b1/weekly" and week["durationS"] == 604800
        shared = dict(usage["scoped"][1], group="Ultra", name="Ultra · weekly")
        ids = [w["id"] for w in usage_windows({"scoped": [*usage["scoped"], shared]})]
        assert len(set(ids)) == 3  # two groups on one bucket keep their own ids

    def test_rows_carry_windows_and_source(self):
        from ccswap.json_output import usage_row_fields

        fresh = usage_row_fields({"five_hour": {"pct": 1.0}}, usage_fetched_at=1.0)
        assert fresh["windowsSource"] == "usage" and fresh["windows"][0]["id"] == "5h"
        stale = usage_row_fields(
            None, usage_fetched_at=1.0, last_good_usage={"five_hour": {"pct": 2.0}})
        assert stale["windowsSource"] == "lastGood" and stale["windows"][0]["pct"] == 2.0
        none = usage_row_fields("token expired")
        assert none["windows"] == [] and none["windowsSource"] is None


class TestUsageDetailsJson:
    def test_details_round_trip(self):
        from ccswap.json_output import usage_from_json, usage_to_json

        seen = time.time()
        internal = {
            "five_hour": {"pct": 5.0},
            "spend_off": {"reason": "out_of_credits", "user_disabled": False},
            "binding": "Fable",
            "scoped": [{"name": "Fable", "pct": 3.0, "share": 50.0}],
            "early_resets": [{"window": "5h", "due": "2099-01-01T00:00:00+00:00", "seen_at": seen}],
        }
        out = usage_to_json(internal)
        assert out["spendOff"] == {"reason": "out_of_credits", "userDisabled": False}
        assert out["binding"] == "Fable" and out["scoped"][0]["share"] == 50.0
        assert out["earlyResets"] == [
            {"window": "5h", "due": "2099-01-01T00:00:00+00:00", "seenAt": seen}
        ]
        back = usage_from_json(out)
        back["five_hour"].pop("countdown", None)
        back["five_hour"].pop("clock", None)
        assert back == internal

    def test_spend_limit_reached_round_trips(self):
        from ccswap.json_output import usage_from_json, usage_to_json

        internal = {"spend": {"pct": 100.0, "used": 5.0, "limit": 5.0,
                              "currency": "USD", "limit_reached": True}}
        out = usage_to_json(internal)
        assert out["spend"]["limitReached"] is True
        assert usage_from_json(out)["spend"]["limit_reached"] is True

    @pytest.mark.parametrize("key,value", [
        ("spendOff", "x"), ("spendOff", {"reason": 1, "userDisabled": True}),
        ("spendOff", {"reason": None}), ("binding", ""), ("earlyResets", "x"),
        ("earlyResets", [{"window": "5h"}]),
        ("earlyResets", [{"window": "5h", "due": "notatime", "seenAt": 1}]),
    ])
    def test_malformed_details_are_refused(self, key, value):
        from ccswap.json_output import usage_from_json

        with pytest.raises(ValueError):
            usage_from_json({"fiveHour": {"pct": 1}, key: value})

    def test_a_non_boolean_limit_reached_is_refused(self):
        from ccswap.json_output import usage_from_json

        spend = {"pct": 1, "used": 1, "limit": 5, "currency": "USD", "limitReached": "yes"}
        with pytest.raises(ValueError, match="limitReached"):
            usage_from_json({"spend": spend})

    def test_binding_is_not_exported_once_that_window_has_reset(self):
        from ccswap.json_output import usage_to_json

        passed = {"five_hour": {"pct": 5.0, "resets_at": "2000-01-01T00:00:00+00:00"}, "binding": "5h"}
        assert "binding" not in usage_to_json(passed)
        live = {"five_hour": {"pct": 5.0, "resets_at": "2099-01-01T00:00:00+00:00"}, "binding": "5h"}
        assert usage_to_json(live)["binding"] == "5h"

    def test_30d_scoped_window_duration_and_no_weekly_pace(self):
        from ccswap.json_output import usage_to_json, usage_windows

        now = 1_700_000_000.0
        resets_at = (datetime.fromtimestamp(now, tz=timezone.utc) + timedelta(days=10)).isoformat()
        usage = {
            "spend": {"used": 42.5, "limit": 180.0, "pct": 23.6, "currency": "USD"},
            "scoped": [{"name": "30d Ultra", "window": "30d", "pct": 23.6, "resets_at": resets_at}],
        }
        projected = usage_to_json(usage, fetched_at=now)
        assert projected["spend"]["used"] == 42.5
        assert projected["scoped"][0]["window"] == "30d"
        assert "aheadOfPace" not in projected["scoped"][0]

        windows = usage_windows(usage, fetched_at=now)
        assert len(windows) == 1
        assert windows[0]["label"] == "30d Ultra"
        assert windows[0]["durationS"] == 30 * 86400
        assert "aheadOfPace" not in windows[0]
