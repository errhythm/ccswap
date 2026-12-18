"""Tests for settings.json load/save/merge (settings.py)."""

from __future__ import annotations

import argparse
import json
import logging
import stat
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from ccswap.exceptions import ConfigError
from ccswap.settings import (
    BurnSettings,
    ClaudeIntegrationSettings,
    MenuBarConfig,
    CredentialSettings,
    SETTING_SPECS,
    atomic_write_json,
    AutoSwitchSettings,
    RunSettings,
    UiSettings,
    UnrecognizedKey,
    TelemetrySettings,
    UpdateSettings,
    HistorySettings,
    NotifySettings,
    GuardSettings,
    UsageSettings,
    _read_raw,
    effective_settings,
    explicit_share_history,
    load_run_settings,
    load_settings,
    load_ui_settings,
    load_update_settings,
    load_usage_settings,
    log_unrecognized_keys,
    merged_with_cli,
    effective_model_names,
    gate_thresholds,
    parse_model_thresholds,
    parse_window_selection,
    with_model_threshold,
    save_settings,
    set_setting,
    settings_path,
    settings_write_path,
    unrecognized_keys,
    unset_setting,
)


def _args(**kwargs) -> argparse.Namespace:
    defaults = {
        "threshold": None,
        "weekly_threshold": None,
        "interval": None,
        "cooldown": None,
        "include_api_key_accounts": None,
        "strategy": None,
    }
    defaults.update(kwargs)
    return argparse.Namespace(**defaults)


class TestLoadSettings:
    def test_missing_file_gives_defaults(self, tmp_path: Path):
        assert load_settings(tmp_path) == AutoSwitchSettings()

    def test_corrupt_file_gives_defaults(self, tmp_path: Path):
        settings_path(tmp_path).write_text("{not json")
        assert load_settings(tmp_path) == AutoSwitchSettings()

    def test_non_object_gives_defaults(self, tmp_path: Path):
        settings_path(tmp_path).write_text("[1, 2]")
        assert load_settings(tmp_path) == AutoSwitchSettings()

    def test_partial_section_fills_defaults(self, tmp_path: Path):
        settings_path(tmp_path).write_text(
            json.dumps({"schemaVersion": 1, "autoswitch": {"threshold": 80}})
        )
        loaded = load_settings(tmp_path)
        assert loaded.threshold == 80.0
        assert loaded.interval_seconds == AutoSwitchSettings().interval_seconds

    def test_values_are_clamped(self, tmp_path: Path):
        settings_path(tmp_path).write_text(json.dumps({
            "autoswitch": {
                "threshold": 200,
                "intervalSeconds": 1,
                "hysteresisPct": -5,
                "unhealthyTicks": 0,
            }
        }))
        loaded = load_settings(tmp_path)
        assert loaded.threshold == 99.9
        assert loaded.interval_seconds == 15.0  # usage-cache TTL floor
        assert loaded.hysteresis_pct == 0.0
        assert loaded.unhealthy_ticks == 1

    def test_bad_types_fall_back_to_defaults(self, tmp_path: Path):
        settings_path(tmp_path).write_text(json.dumps({
            "autoswitch": {"threshold": "high", "includeApiKeyAccounts": 1}
        }))
        loaded = load_settings(tmp_path)
        assert loaded.threshold == AutoSwitchSettings().threshold
        assert loaded.include_api_key_accounts is True

    def test_quoted_false_does_not_enable_api_key_accounts(self, tmp_path: Path):
        settings_path(tmp_path).write_text(
            json.dumps({"autoswitch": {"includeApiKeyAccounts": "false"}})
        )
        assert load_settings(tmp_path).include_api_key_accounts is False

    def test_quoted_bool_words_are_read_by_their_word(self, tmp_path: Path):
        settings_path(tmp_path).write_text(
            json.dumps({"autoswitch": {"includeApiKeyAccounts": "TRUE"}})
        )
        assert load_settings(tmp_path).include_api_key_accounts is True

    def test_unparseable_bool_falls_back_to_the_default(self, tmp_path: Path):
        settings_path(tmp_path).write_text(
            json.dumps({"autoswitch": {"includeApiKeyAccounts": "maybe"}})
        )
        assert load_settings(tmp_path).include_api_key_accounts is False

    def test_unsupported_strategy_falls_back_to_best(self, tmp_path: Path):
        settings_path(tmp_path).write_text(
            json.dumps({"autoswitch": {"strategy": "chaos"}})
        )
        assert load_settings(tmp_path).strategy == "best"

    def test_consume_first_is_a_valid_strategy(self, tmp_path: Path):
        settings_path(tmp_path).write_text(
            json.dumps({"autoswitch": {"strategy": "consume-first"}})
        )
        assert load_settings(tmp_path).strategy == "consume-first"

    def test_set_strategy_consume_first(self, tmp_path: Path):
        set_setting(tmp_path, "autoswitch.strategy", "consume-first")
        assert load_settings(tmp_path).strategy == "consume-first"

    def test_windows_defaults_to_both(self, tmp_path: Path):
        assert load_settings(tmp_path).windows == "both"

    def test_set_windows_5h(self, tmp_path: Path):
        set_setting(tmp_path, "autoswitch.windows", "5h")
        assert load_settings(tmp_path).windows == "5h"

    def test_unsupported_windows_falls_back_to_both(self, tmp_path: Path):
        settings_path(tmp_path).write_text(
            json.dumps({"autoswitch": {"windows": "1d"}})
        )
        assert load_settings(tmp_path).windows == "both"


class TestSaveSettings:
    def test_roundtrip(self, tmp_path: Path):
        custom = AutoSwitchSettings(threshold=85.0, cooldown_seconds=60.0)
        save_settings(tmp_path, custom)
        assert load_settings(tmp_path) == custom

    def test_unknown_keys_survive(self, tmp_path: Path):
        settings_path(tmp_path).write_text(json.dumps({
            "schemaVersion": 1,
            "futureSection": {"x": 1},
            "autoswitch": {"threshold": 80, "futureKnob": True},
        }))
        save_settings(tmp_path, AutoSwitchSettings(threshold=70.0))
        raw = json.loads(settings_path(tmp_path).read_text())
        assert raw["futureSection"] == {"x": 1}
        assert raw["autoswitch"]["futureKnob"] is True
        assert raw["autoswitch"]["threshold"] == 70.0

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
    def test_file_mode_is_0600(self, tmp_path: Path):
        save_settings(tmp_path, AutoSwitchSettings())
        mode = stat.S_IMODE(settings_path(tmp_path).stat().st_mode)
        assert mode == 0o600


class TestUiSettings:
    def test_missing_file_defaults_to_auto(self, tmp_path: Path):
        assert load_ui_settings(tmp_path) == UiSettings(theme="auto")

    def test_reads_auto(self, tmp_path: Path):
        settings_path(tmp_path).write_text(json.dumps({"ui": {"theme": "auto"}}))
        assert load_ui_settings(tmp_path).theme == "auto"

    def test_reads_light(self, tmp_path: Path):
        settings_path(tmp_path).write_text(json.dumps({"ui": {"theme": "light"}}))
        assert load_ui_settings(tmp_path).theme == "light"

    def test_unknown_theme_clamps_to_default(self, tmp_path: Path):
        settings_path(tmp_path).write_text(json.dumps({"ui": {"theme": "purple"}}))
        assert load_ui_settings(tmp_path).theme == "auto"

    def test_set_and_unset_ui_theme(self, tmp_path: Path):
        assert set_setting(tmp_path, "ui.theme", "light") == "light"
        raw = json.loads(settings_path(tmp_path).read_text())
        assert raw == {"schemaVersion": 1, "ui": {"theme": "light"}}
        assert unset_setting(tmp_path, "ui.theme") is True
        assert "ui" not in json.loads(settings_path(tmp_path).read_text())

    def test_ui_view_round_trips(self, tmp_path: Path):
        assert set_setting(tmp_path, "ui.view", "codex") == "codex"
        assert load_ui_settings(tmp_path).view == "codex"

    def test_ui_mask_round_trips(self, tmp_path: Path):
        assert load_ui_settings(tmp_path).mask is False
        assert set_setting(tmp_path, "ui.mask", "on") is True
        assert load_ui_settings(tmp_path).mask is True
        raw = json.loads(settings_path(tmp_path).read_text())
        assert raw["ui"]["mask"] is True

    def test_star_prompt_defaults_to_on(self, tmp_path: Path):
        assert load_ui_settings(tmp_path).star_prompt is True

    def test_star_prompt_round_trips(self, tmp_path: Path):
        assert set_setting(tmp_path, "ui.starPrompt", "off") is False
        assert load_ui_settings(tmp_path).star_prompt is False
        raw = json.loads(settings_path(tmp_path).read_text())
        assert raw == {"schemaVersion": 1, "ui": {"starPrompt": False}}

    @pytest.mark.parametrize("value", ["false", 0, None])
    def test_non_boolean_star_prompt_falls_back_to_default(self, tmp_path: Path, value):
        settings_path(tmp_path).write_text(json.dumps({"ui": {"starPrompt": value}}))
        assert load_ui_settings(tmp_path).star_prompt is True

    def test_invalid_mask_does_not_reset_view(self, tmp_path: Path):
        settings_path(tmp_path).write_text(
            json.dumps({"ui": {"mask": "yes", "view": "codex", "theme": "light"}})
        )
        loaded = load_ui_settings(tmp_path)
        assert loaded.mask is False
        assert loaded.view == "codex"
        assert loaded.theme == "light"

    def test_invalid_theme_does_not_reset_view(self, tmp_path: Path):
        settings_path(tmp_path).write_text(
            json.dumps({"ui": {"theme": "chartreuse", "view": "codex"}})
        )
        loaded = load_ui_settings(tmp_path)
        assert loaded.theme == "auto"
        assert loaded.view == "codex"

    def test_set_rejects_bad_choice(self, tmp_path: Path):
        with pytest.raises(ConfigError, match="dark, light"):
            set_setting(tmp_path, "ui.theme", "purple")

    def test_org_tag_defaults_auto_round_trips_and_ignores_bad_values(
        self, tmp_path: Path
    ):
        assert load_ui_settings(tmp_path).org_tag == "auto"
        assert set_setting(tmp_path, "ui.orgTag", "off") == "off"
        assert load_ui_settings(tmp_path).org_tag == "off"
        with pytest.raises(ConfigError, match="auto, on, off"):
            set_setting(tmp_path, "ui.orgTag", "sometimes")
        raw = {"ui": {"orgTag": "no", "theme": "light"}}
        settings_path(tmp_path).write_text(json.dumps(raw))
        assert load_ui_settings(tmp_path) == UiSettings(theme="light")
        raw = {"ui": {"orgTag": "on", "theme": "purple"}}
        settings_path(tmp_path).write_text(json.dumps(raw))
        assert load_ui_settings(tmp_path) == UiSettings(org_tag="on")


class TestRunSettings:
    def test_missing_file_defaults_to_per_account_history(self, tmp_path: Path):
        assert load_run_settings(tmp_path) == RunSettings(share_history=False)

    def test_reads_share_history(self, tmp_path: Path):
        settings_path(tmp_path).write_text(json.dumps({"run": {"shareHistory": False}}))
        assert load_run_settings(tmp_path).share_history is False

    def test_non_bool_falls_back_to_default(self, tmp_path: Path):
        # "no" is truthy as a string and falsy in intent: neither reading is
        # taken, the default is.
        settings_path(tmp_path).write_text(json.dumps({"run": {"shareHistory": "yes"}}))
        assert load_run_settings(tmp_path).share_history is False

    def test_explicit_value_is_none_until_the_user_sets_one(self, tmp_path: Path):
        """The loader answers "what applies"; this one, "who decided"."""
        assert explicit_share_history(tmp_path) is None
        settings_path(tmp_path).write_text(json.dumps({"run": {"shareHistory": "no"}}))
        assert explicit_share_history(tmp_path) is None  # not a choice either

    @pytest.mark.parametrize("chosen", [True, False])
    def test_explicit_value_is_the_one_in_the_file(self, tmp_path: Path, chosen):
        # True included: equal to the default, and still the user's own.
        set_setting(tmp_path, "run.shareHistory", str(chosen).lower())
        assert explicit_share_history(tmp_path) is chosen
        assert load_run_settings(tmp_path).share_history is chosen

    def test_unset_goes_back_to_the_default(self, tmp_path: Path):
        set_setting(tmp_path, "run.shareHistory", "true")
        assert unset_setting(tmp_path, "run.shareHistory") is True
        assert explicit_share_history(tmp_path) is None
        assert load_run_settings(tmp_path).share_history is False

    def test_set_share_history(self, tmp_path: Path):
        assert set_setting(tmp_path, "run.shareHistory", "true") is True
        raw = json.loads(settings_path(tmp_path).read_text())
        assert raw == {"schemaVersion": 1, "run": {"shareHistory": True}}


class TestUpdateSettings:
    def test_missing_file_checks(self, tmp_path: Path):
        assert load_update_settings(tmp_path) == UpdateSettings(check=True)

    def test_reads_false(self, tmp_path: Path):
        settings_path(tmp_path).write_text(json.dumps({"updates": {"check": False}}))
        assert load_update_settings(tmp_path).check is False

    def test_non_boolean_falls_back_to_default(self, tmp_path: Path):
        settings_path(tmp_path).write_text(json.dumps({"updates": {"check": "false"}}))
        assert load_update_settings(tmp_path).check is True

    def test_set_and_unset_updates_check(self, tmp_path: Path):
        assert set_setting(tmp_path, "updates.check", "false") is False
        raw = json.loads(settings_path(tmp_path).read_text())
        assert raw == {"schemaVersion": 1, "updates": {"check": False}}
        assert load_update_settings(tmp_path).check is False
        assert unset_setting(tmp_path, "updates.check") is True
        assert "updates" not in json.loads(settings_path(tmp_path).read_text())


class TestUsageSettings:
    def test_missing_file_leaves_header_probe_off(self, tmp_path: Path):
        # Opt-in: each probe is a real inference request on the subscription.
        assert load_usage_settings(tmp_path) == UsageSettings(header_probe=False)

    def test_reads_true(self, tmp_path: Path):
        settings_path(tmp_path).write_text(
            json.dumps({"usage": {"headerProbe": True}})
        )
        assert load_usage_settings(tmp_path).header_probe is True

    def test_non_bool_falls_back_to_default(self, tmp_path: Path):
        # A string "true" is not True: never bool(str).
        settings_path(tmp_path).write_text(
            json.dumps({"usage": {"headerProbe": "true"}})
        )
        assert load_usage_settings(tmp_path).header_probe is False

    def test_set_and_unset_header_probe(self, tmp_path: Path):
        assert set_setting(tmp_path, "usage.headerProbe", "true") is True
        raw = json.loads(settings_path(tmp_path).read_text())
        assert raw == {"schemaVersion": 1, "usage": {"headerProbe": True}}
        assert load_usage_settings(tmp_path).header_probe is True
        assert unset_setting(tmp_path, "usage.headerProbe") is True
        assert load_usage_settings(tmp_path).header_probe is False

    def test_fable_probe_is_an_opt_in_of_its_own(self, tmp_path: Path):
        # Agreeing to a Haiku token is not agreeing to spend Fable quota.
        assert set_setting(tmp_path, "usage.headerProbe", "true") is True
        assert load_usage_settings(tmp_path) == UsageSettings(
            header_probe=True, fable_probe=False
        )
        assert set_setting(tmp_path, "usage.fableProbe", "true") is True
        assert load_usage_settings(tmp_path) == UsageSettings(
            header_probe=True, fable_probe=True
        )
        assert unset_setting(tmp_path, "usage.fableProbe") is True
        assert load_usage_settings(tmp_path).fable_probe is False

    def test_request_log_is_off_until_set(self, tmp_path: Path):
        assert load_usage_settings(tmp_path).request_log is False
        assert set_setting(tmp_path, "usage.requestLog", "true") is True
        assert load_usage_settings(tmp_path) == UsageSettings(request_log=True)
        assert unset_setting(tmp_path, "usage.requestLog") is True
        assert load_usage_settings(tmp_path).request_log is False

    def test_a_non_bool_key_does_not_take_the_other_one_down(
        self, tmp_path: Path, caplog
    ):
        settings_path(tmp_path).write_text(
            json.dumps({"usage": {"headerProbe": True, "fableProbe": "yes"}})
        )
        with caplog.at_level(logging.WARNING, logger="ccswap"):
            loaded = load_usage_settings(tmp_path)
        assert loaded == UsageSettings(header_probe=True, fable_probe=False)
        assert "usage.fableProbe must be true or false" in caplog.text


class TestSettingSpecs:
    def test_registry_covers_every_dataclass_field(self):
        by_section: dict[str, set[str]] = {}
        for spec in SETTING_SPECS.values():
            by_section.setdefault(spec.section, set()).add(spec.field)
        assert by_section["autoswitch"] == {
            f.name for f in AutoSwitchSettings.__dataclass_fields__.values()
        }
        assert by_section["ui"] == {
            f.name for f in UiSettings.__dataclass_fields__.values()
        }
        assert by_section["run"] == {
            f.name for f in RunSettings.__dataclass_fields__.values()
        }
        assert by_section["updates"] == {
            f.name for f in UpdateSettings.__dataclass_fields__.values()
        }
        assert by_section["usage"] == {
            f.name for f in UsageSettings.__dataclass_fields__.values()
        }
        assert by_section["notify"] == {
            f.name for f in NotifySettings.__dataclass_fields__.values()
        }
        assert by_section["guard"] == {
            f.name for f in GuardSettings.__dataclass_fields__.values()
        }
        assert by_section["burn"] == {
            f.name
            for f in BurnSettings.__dataclass_fields__.values()
            if f.name != "peers"
        }

    def test_defaults_match_dataclass(self):
        sources = {
            "autoswitch": AutoSwitchSettings(),
            "ui": UiSettings(),
            "credentials": CredentialSettings(),
            "claude": ClaudeIntegrationSettings(),
            "run": RunSettings(),
            "updates": UpdateSettings(),
            "usage": UsageSettings(),
            "menubar": MenuBarConfig(),
            "telemetry": TelemetrySettings(),
            "notify": NotifySettings(),
            "guard": GuardSettings(),
            "history": HistorySettings(),
            "burn": BurnSettings(),
        }
        for spec in SETTING_SPECS.values():
            assert spec.default == getattr(sources[spec.section], spec.field)


class TestParseWindowSelection:
    def test_both_is_the_default(self):
        assert parse_window_selection("both") == ("5h", "7d")
        assert parse_window_selection(None) == ("5h", "7d")

    def test_5h_narrows_to_the_session_window(self):
        assert parse_window_selection("5h") == ("5h",)

    def test_7d_narrows_to_the_weekly_window(self):
        assert parse_window_selection("7d") == ("7d",)

    def test_unrecognized_value_degrades_to_both(self):
        assert parse_window_selection("1d") == ("5h", "7d")
        assert parse_window_selection("") == ("5h", "7d")


class TestSetUnsetSetting:
    def test_set_writes_minimal_file(self, tmp_path: Path):
        value = set_setting(tmp_path, "autoswitch.threshold", "80")
        assert value == 80.0
        raw = json.loads(settings_path(tmp_path).read_text())
        assert raw == {"schemaVersion": 1, "autoswitch": {"threshold": 80.0}}

    def test_set_int_kind_coerces_and_rejects_floats(self, tmp_path: Path):
        assert set_setting(tmp_path, "autoswitch.unhealthyTicks", "5") == 5
        with pytest.raises(ConfigError, match="integer"):
            set_setting(tmp_path, "autoswitch.unhealthyTicks", "3.5")

    def test_set_rejects_out_of_range_without_writing(self, tmp_path: Path):
        with pytest.raises(ConfigError, match="between 40 and 99.9"):
            set_setting(tmp_path, "autoswitch.threshold", "200")
        with pytest.raises(ConfigError, match="between 40 and 99.9"):
            set_setting(tmp_path, "autoswitch.threshold", "39.9")
        assert not settings_path(tmp_path).exists()

    def test_set_accepts_the_lower_bound(self, tmp_path: Path):
        assert set_setting(tmp_path, "autoswitch.threshold", "40") == 40.0
        assert load_settings(tmp_path).threshold == 40.0

    def test_set_rejects_unknown_key(self, tmp_path: Path):
        with pytest.raises(ConfigError, match="unknown setting"):
            set_setting(tmp_path, "autoswitch.bogus", "1")

    def test_set_string_kind_round_trips(self, tmp_path: Path):
        assert set_setting(tmp_path, "autoswitch.model", "Fable") == "Fable"
        raw = json.loads(settings_path(tmp_path).read_text())
        assert raw["autoswitch"]["model"] == "Fable"
        assert load_settings(tmp_path).model == "Fable"

    def test_set_string_kind_rejects_empty(self, tmp_path: Path):
        with pytest.raises(ConfigError, match="unset"):
            set_setting(tmp_path, "autoswitch.model", "   ")
        assert not settings_path(tmp_path).exists()

    def test_garbage_model_value_falls_back_to_none(self, tmp_path: Path):
        settings_path(tmp_path).write_text(
            json.dumps({"autoswitch": {"model": 123}})
        )
        assert load_settings(tmp_path).model is None

    def test_set_rejects_bool_words_strictly(self, tmp_path: Path):
        assert set_setting(tmp_path, "autoswitch.includeApiKeyAccounts", "FALSE") is False
        with pytest.raises(ConfigError, match="true or false"):
            set_setting(tmp_path, "autoswitch.includeApiKeyAccounts", "falsy")

    def test_set_on_corrupt_file_raises_and_preserves_it(self, tmp_path: Path):
        settings_path(tmp_path).write_text("{not json")
        with pytest.raises(ConfigError, match="not valid JSON"):
            set_setting(tmp_path, "autoswitch.threshold", "80")
        assert settings_path(tmp_path).read_text() == "{not json"

    def test_unset_removes_key_and_empty_section(self, tmp_path: Path):
        set_setting(tmp_path, "autoswitch.threshold", "80")
        assert unset_setting(tmp_path, "autoswitch.threshold") is True
        raw = json.loads(settings_path(tmp_path).read_text())
        assert "autoswitch" not in raw

    def test_unset_stamps_schema_version_on_unversioned_file(self, tmp_path: Path):
        settings_path(tmp_path).write_text(
            json.dumps({"autoswitch": {"threshold": 80}})
        )
        assert unset_setting(tmp_path, "autoswitch.threshold") is True
        raw = json.loads(settings_path(tmp_path).read_text())
        assert raw["schemaVersion"] == 1

    def test_unset_absent_key_is_noop(self, tmp_path: Path):
        assert unset_setting(tmp_path, "autoswitch.threshold") is False
        assert not settings_path(tmp_path).exists()


class TestEffectiveSettings:
    @pytest.fixture(autouse=True)
    def _no_claude_cli(self):
        # The mod row's live state comes from `claude plugin list`.
        with patch("ccswap.claude_integration.mod_installed", return_value=False):
            yield

    def test_missing_file_reports_all_defaults(self, tmp_path: Path):
        rows = effective_settings(tmp_path)
        assert len(rows) == len(SETTING_SPECS)
        assert all(not is_set for _, _, is_set in rows)

    def test_presence_not_value_equality_marks_set(self, tmp_path: Path):
        set_setting(tmp_path, "autoswitch.threshold", "90")  # equals default
        by_key = {spec.dotted: is_set for spec, _, is_set in effective_settings(tmp_path)}
        assert by_key["autoswitch.threshold"] is True
        assert by_key["autoswitch.intervalSeconds"] is False


def _settings_warnings(caplog) -> list[str]:
    """The settings.json lines in the captured log, and no one else's."""
    return [
        message
        for message in (r.getMessage() for r in caplog.records)
        if message.startswith("settings.json:")
    ]


class TestUnrecognizedKeys:
    """A key nothing reads stays in the file and changes nothing;
    `unrecognized_keys` is what names it."""

    def test_typoed_keys_are_named_with_the_key_they_resemble(self, tmp_path: Path):
        settings_path(tmp_path).write_text(json.dumps({
            "schemaVersion": 1,
            "autoswitch": {
                "threshold": 98.0, "hysteresisPCT": 5, "cooldownSecond": 600,
            },
        }))
        assert unrecognized_keys(tmp_path) == [
            UnrecognizedKey("autoswitch.hysteresisPCT", "autoswitch.hysteresisPct"),
            UnrecognizedKey("autoswitch.cooldownSecond", "autoswitch.cooldownSeconds"),
        ]
        # The file is still read as before: the correct key applies and the
        # mistyped ones leave their settings at the default.
        loaded = load_settings(tmp_path)
        assert loaded.threshold == 98.0
        assert loaded.hysteresis_pct == AutoSwitchSettings().hysteresis_pct
        assert loaded.cooldown_seconds == AutoSwitchSettings().cooldown_seconds

    def test_mistyped_section_is_named(self, tmp_path: Path):
        settings_path(tmp_path).write_text(
            json.dumps({"autoSwitch": {"threshold": 70}})
        )
        assert unrecognized_keys(tmp_path) == [
            UnrecognizedKey("autoSwitch", "autoswitch")
        ]
        assert load_settings(tmp_path) == AutoSwitchSettings()

    def test_unrelated_key_gets_no_suggestion(self, tmp_path: Path):
        settings_path(tmp_path).write_text(json.dumps({
            "futureSection": {"x": 1},
            "autoswitch": {"graceSeconds": 30},
            "ui": {"font": "mono"},
        }))
        assert unrecognized_keys(tmp_path) == [
            UnrecognizedKey("futureSection"),
            UnrecognizedKey("autoswitch.graceSeconds"),
            UnrecognizedKey("ui.font"),
        ]

    @pytest.mark.parametrize(
        "written, meant",
        [
            ("Strategy", "strategy"),
            ("treshold", "threshold"),
            ("models", "model"),
            ("weekly_threshold", "weeklyThreshold"),
            # A shortened name, as the `cswap auto` flags spell these two.
            ("interval", "intervalSeconds"),
            ("cooldown", "cooldownSeconds"),
            ("hysteresis", "hysteresisPct"),
            # Shares a word with a real key, or is too short to mean one.
            ("graceSeconds", None),
            ("holdSeconds", None),
            ("maxThreshold", None),
            ("order", None),
            ("th", None),
        ],
    )
    def test_suggestion_only_for_a_near_miss(self, tmp_path: Path, written, meant):
        settings_path(tmp_path).write_text(
            json.dumps({"autoswitch": {written: 1}})
        )
        (item,) = unrecognized_keys(tmp_path)
        assert item.dotted == f"autoswitch.{written}"
        assert item.suggestion == (f"autoswitch.{meant}" if meant else None)

    def test_setting_written_flat_at_the_top_level_is_told_where_it_belongs(
        self, tmp_path: Path
    ):
        settings_path(tmp_path).write_text(json.dumps({"autoswitch.threshold": 80}))
        (item,) = unrecognized_keys(tmp_path)
        assert item == UnrecognizedKey("autoswitch.threshold", "autoswitch.threshold")
        assert item.describe() == (
            "'autoswitch.threshold' is not a key this version reads, so it has "
            "no effect; it belongs inside 'autoswitch' as 'threshold'"
        )
        assert load_settings(tmp_path) == AutoSwitchSettings()

    def test_key_is_quoted_so_stray_whitespace_shows(self, tmp_path: Path):
        settings_path(tmp_path).write_text(
            json.dumps({"autoswitch": {"threshold ": 80, "a\nb": 1}})
        )
        spaced, broken = (item.describe() for item in unrecognized_keys(tmp_path))
        assert spaced.startswith("'autoswitch.threshold ' is not a key")
        assert spaced.endswith("did you mean autoswitch.threshold?")
        assert "\n" not in broken

    def test_every_registered_key_is_recognized(self, tmp_path: Path):
        raw: dict = {"schemaVersion": 1}
        for spec in SETTING_SPECS.values():
            raw.setdefault(spec.section, {})[spec.json_key] = spec.default
        settings_path(tmp_path).write_text(json.dumps(raw))
        assert unrecognized_keys(tmp_path) == []

    @pytest.mark.parametrize("content", [None, "{not json", "[1, 2]", "{}"])
    def test_missing_corrupt_or_empty_file_reports_nothing(
        self, tmp_path: Path, content
    ):
        if content is not None:
            settings_path(tmp_path).write_text(content)
        assert unrecognized_keys(tmp_path) == []

    def test_section_that_is_not_an_object_is_not_searched(self, tmp_path: Path):
        settings_path(tmp_path).write_text(json.dumps({"autoswitch": "best"}))
        assert unrecognized_keys(tmp_path) == []

    def test_log_names_each_ignored_key(self, tmp_path: Path, caplog):
        settings_path(tmp_path).write_text(json.dumps({
            "autoswitch": {"hysteresisPCT": 5, "futureKnob": True},
        }))
        with caplog.at_level(logging.WARNING, logger="ccswap"):
            log_unrecognized_keys(tmp_path)
        assert _settings_warnings(caplog) == [
            "settings.json: 'autoswitch.hysteresisPCT' is not a key this version "
            "reads, so it has no effect; did you mean autoswitch.hysteresisPct?",
            "settings.json: 'autoswitch.futureKnob' is not a key this version "
            "reads, so it has no effect",
        ]

    def test_loading_does_not_log_ignored_keys(self, tmp_path: Path, caplog):
        """The loaders run on every command; only a starting loop logs."""
        settings_path(tmp_path).write_text(
            json.dumps({"autoswitch": {"hysteresisPCT": 5}, "ui": {"them": "dark"}})
        )
        with caplog.at_level(logging.WARNING, logger="ccswap"):
            load_settings(tmp_path)
            load_ui_settings(tmp_path)
            load_run_settings(tmp_path)
            load_update_settings(tmp_path)
            load_usage_settings(tmp_path)
            effective_settings(tmp_path)
        assert _settings_warnings(caplog) == []


class TestMergedWithCli:
    def test_no_flags_returns_settings_unchanged(self):
        base = AutoSwitchSettings(threshold=80.0)
        assert merged_with_cli(base, _args()) is base

    def test_cli_beats_settings(self):
        base = AutoSwitchSettings(threshold=80.0, cooldown_seconds=10.0)
        merged = merged_with_cli(base, _args(threshold=60.0, interval=30.0))
        assert merged.threshold == 60.0
        assert merged.interval_seconds == 30.0
        assert merged.cooldown_seconds == 10.0  # untouched

    def test_cli_values_are_clamped(self):
        merged = merged_with_cli(AutoSwitchSettings(), _args(interval=1.0))
        assert merged.interval_seconds == 15.0

    def test_boolean_override(self):
        merged = merged_with_cli(
            AutoSwitchSettings(), _args(include_api_key_accounts=True)
        )
        assert merged.include_api_key_accounts is True

    def test_model_override(self):
        merged = merged_with_cli(AutoSwitchSettings(), _args(model="Fable"))
        assert merged.model == "Fable"

    def test_strategy_override(self):
        merged = merged_with_cli(AutoSwitchSettings(), _args(strategy="consume-first"))
        assert merged.strategy == "consume-first"


class TestAtomicWriteThroughSymlink:
    """A rename does not follow links, so renaming onto a symlinked path
    detaches it and the target silently stops updating. Covers the write
    itself plus the two placement decisions it forces: the temp file goes
    beside the RESOLVED target (else EXDEV across mounts), the 0700 chmod
    stays on the directory cswap owns (else it narrows — or cannot touch —
    a foreign one)."""

    def test_write_preserves_the_link_and_updates_the_target(self, tmp_path):
        repo = tmp_path / "repo"; repo.mkdir()
        live = tmp_path / "live"; live.mkdir()
        tracked = repo / "settings.json"
        tracked.write_text(json.dumps({"tracked": True}))
        link = live / "settings.json"
        link.symlink_to(tracked)

        atomic_write_json(link, {"written": "through"})

        assert link.is_symlink(), "the dotfiles link must survive the write"
        assert json.loads(tracked.read_text()) == {"written": "through"}

    @pytest.mark.skipif(
        not hasattr(os.path, "ALLOW_MISSING"),
        reason="pre-3.12.11 resolver refuses a dangling link",
    )
    def test_dangling_link_writes_where_it_points(self, tmp_path):
        target = tmp_path / "gone" / "settings.json"
        link = tmp_path / "settings.json"
        link.symlink_to(target)

        atomic_write_json(link, {"dangling": "ok"})

        assert link.is_symlink()
        assert json.loads(target.read_text()) == {"dangling": "ok"}

    def test_plain_file_write_unchanged(self, tmp_path):
        p = tmp_path / "settings.json"
        atomic_write_json(p, {"plain": 1})
        assert not p.is_symlink()
        assert json.loads(p.read_text()) == {"plain": 1}

    def test_temp_file_is_created_beside_the_target(self, tmp_path, monkeypatch):
        """Beside the LINK, the rename hits EXDEV whenever the target is on
        another mount — the write fails outright. Assert the placement
        directly; staging two filesystems in a unit test is not portable."""
        import tempfile
        repo = tmp_path / "repo"; repo.mkdir()
        live = tmp_path / "live"; live.mkdir()
        tracked = repo / "settings.json"; tracked.write_text("{}")
        link = live / "settings.json"; link.symlink_to(tracked)
        seen = []
        real_mkstemp = tempfile.mkstemp
        monkeypatch.setattr(
            tempfile, "mkstemp",
            lambda *a, **kw: (seen.append(kw.get("dir")), real_mkstemp(*a, **kw))[1],
        )

        atomic_write_json(link, {"x": 1})

        assert seen == [str(repo)], f"tmp must land beside the target, got {seen}"

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
    def test_hardening_stays_on_the_directory_cswap_owns(self, tmp_path):
        """The 0700 belongs to cswap's own dir. On the target's parent it
        would narrow a foreign directory, and raise PermissionError when
        that parent cannot be chmod'ed at all."""
        repo = tmp_path / "repo"
        repo.mkdir()
        os.chmod(repo, 0o755)  # mkdir(mode=) is masked by umask
        live = tmp_path / "live"; live.mkdir()
        tracked = repo / "settings.json"; tracked.write_text("{}")
        link = live / "settings.json"; link.symlink_to(tracked)

        atomic_write_json(link, {"x": 1})

        assert (repo.stat().st_mode & 0o777) == 0o755, "foreign dir untouched"
        assert (live.stat().st_mode & 0o777) == 0o700, "our dir hardened"
        assert (tracked.stat().st_mode & 0o777) == 0o600, "file still 0600"


class TestPerGateThresholds:
    def test_unset_gates_inherit_the_shared_threshold(self, tmp_path: Path):
        loaded = load_settings(tmp_path)
        assert loaded.threshold_5h is None
        assert loaded.threshold_7d is None
        assert loaded.model_thresholds is None
        assert gate_thresholds(loaded).overrides == {}

    def test_set_and_unset_each_gate(self, tmp_path: Path):
        assert set_setting(tmp_path, "autoswitch.threshold5h", "80") == 80.0
        assert set_setting(tmp_path, "autoswitch.threshold7d", "70") == 70.0
        assert set_setting(tmp_path, "autoswitch.modelThresholds", "Fable=40, Opus=60") == (
            "Fable=40,Opus=60"
        )
        loaded = load_settings(tmp_path)
        assert loaded.threshold_5h == 80.0
        assert loaded.threshold_7d == 70.0
        assert gate_thresholds(loaded).overrides == {
            "5h": 80.0,
            "7d": 70.0,
            "fable": 40.0,
            "opus": 60.0,
        }
        assert effective_model_names(loaded) == ("Fable", "Opus")
        assert unset_setting(tmp_path, "autoswitch.threshold5h") is True
        assert load_settings(tmp_path).threshold_5h is None

    def test_weekly_threshold_is_an_alias_under_the_specific_gates(self):
        # 7d: threshold7d, then weeklyThreshold. Model M: modelThresholds[M],
        # then weeklyThreshold. 5h never reads weeklyThreshold.
        weekly_only = AutoSwitchSettings(weekly_threshold=97.0, model="Fable,Opus")
        assert gate_thresholds(weekly_only).overrides == {
            "7d": 97.0, "fable": 97.0, "opus": 97.0,
        }
        both = AutoSwitchSettings(
            weekly_threshold=97.0, threshold_7d=95.0, threshold_5h=80.0,
            model="Fable,Opus", model_thresholds="Fable=40",
        )
        gates = gate_thresholds(both)
        assert gates.for_label("5h") == 80.0
        assert gates.for_label("7d") == 95.0
        assert gates.for_label("Fable") == 40.0
        assert gates.for_label("Opus") == 97.0
        assert gate_thresholds(AutoSwitchSettings(threshold_5h=80.0)).for_label("7d") == 90.0

    def test_with_model_threshold_keeps_the_others(self):
        assert with_model_threshold(None, "Fable", 40) == "Fable=40"
        assert with_model_threshold("Opus=60", "Fable", 40) == "Opus=60,Fable=40"
        assert with_model_threshold("Fable=40,Opus=60", "Fable", None) == "Opus=60"
        assert with_model_threshold("Fable=40", "Fable", None) is None

    def test_model_threshold_alone_names_the_gate(self, tmp_path: Path):
        set_setting(tmp_path, "autoswitch.model", "Opus")
        set_setting(tmp_path, "autoswitch.modelThresholds", "Fable=55")
        loaded = load_settings(tmp_path)
        assert effective_model_names(loaded) == ("Opus", "Fable")

    def test_equal_to_the_shared_threshold_is_not_an_override(self):
        loaded = AutoSwitchSettings(threshold=90.0, threshold_5h=90.0, model_thresholds="Fable=90")
        assert gate_thresholds(loaded).overrides == {}
        assert effective_model_names(loaded) == ("Fable",)

    def test_rejects_a_bad_model_threshold(self, tmp_path: Path):
        with pytest.raises(ConfigError, match="Name=PCT"):
            set_setting(tmp_path, "autoswitch.modelThresholds", "Fable")
        with pytest.raises(ConfigError, match="between 1 and 99.9"):
            set_setting(tmp_path, "autoswitch.threshold7d", "0")
        assert not settings_path(tmp_path).exists()

    def test_hand_edited_garbage_disables_the_gate(self, tmp_path: Path):
        settings_path(tmp_path).write_text(json.dumps({
            "autoswitch": {
                "threshold5h": "high",
                "threshold7d": 200,
                "modelThresholds": "nope, Fable=40",
            }
        }))
        loaded = load_settings(tmp_path)
        assert loaded.threshold_5h is None
        assert loaded.threshold_7d == 99.9
        assert loaded.model_thresholds == "Fable=40"
        assert parse_model_thresholds("Fable=40, Fable=10, Opus=oops") == (("Fable", 40.0),)
class TestWeeklyThreshold:
    """`weekly_threshold`: optional, same bounds as `threshold`, forgiving on
    load and loud on `set` — the registry's first optional float."""

    def test_defaults_to_none(self, tmp_path: Path):
        assert AutoSwitchSettings().weekly_threshold is None
        assert load_settings(tmp_path).weekly_threshold is None

    @pytest.mark.parametrize(
        "raw,expected",
        [("97", 97.0), ("970", 99.9), ("10", 50.0), ('"banana"', None), ("null", None)],
    )
    def test_load_clamps_numbers_and_drops_garbage(self, tmp_path: Path, raw, expected):
        settings_path(tmp_path).write_text(
            '{"autoswitch": {"weeklyThreshold": %s}}' % raw
        )
        assert load_settings(tmp_path).weekly_threshold == expected

    @pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
    def test_non_finite_numbers_fall_back_to_defaults(self, tmp_path: Path, literal):
        # json.loads accepts these literals and min/max pass NaN through, so
        # the clamp must treat non-finite as garbage for both lines — a NaN
        # line would never be crossed.
        settings_path(tmp_path).write_text(
            '{"autoswitch": {"threshold": %s, "weeklyThreshold": %s}}'
            % (literal, literal)
        )
        loaded = load_settings(tmp_path)
        assert loaded.threshold == AutoSwitchSettings().threshold
        assert loaded.weekly_threshold is None

    def test_an_integer_too_large_for_a_float_still_clamps(self, tmp_path: Path):
        # Python ints are unbounded; isfinite() on one past float range raises
        # OverflowError. The clamp must keep answering 99.9 for both lines.
        huge = "1" + "0" * 400
        settings_path(tmp_path).write_text(
            '{"autoswitch": {"threshold": %s, "weeklyThreshold": %s}}' % (huge, huge)
        )
        loaded = load_settings(tmp_path)
        assert (loaded.threshold, loaded.weekly_threshold) == (99.9, 99.9)

    def test_set_validates_loudly_and_unset_clears(self, tmp_path: Path):
        with pytest.raises(ConfigError, match="between 50 and 99.9"):
            set_setting(tmp_path, "autoswitch.weeklyThreshold", "970")
        with pytest.raises(ConfigError, match="expects a number.*config unset"):
            set_setting(tmp_path, "autoswitch.weeklyThreshold", "banana")
        assert not settings_path(tmp_path).exists()
        assert set_setting(tmp_path, "autoswitch.weeklyThreshold", "97") == 97.0
        assert load_settings(tmp_path).weekly_threshold == 97.0
        assert unset_setting(tmp_path, "autoswitch.weeklyThreshold") is True
        assert load_settings(tmp_path).weekly_threshold is None

    def test_a_weekly_line_below_the_5h_line_is_accepted(self, tmp_path: Path):
        # "Keep a weekly reserve" is a legitimate policy; no cross-field rule.
        set_setting(tmp_path, "autoswitch.threshold", "90")
        assert set_setting(tmp_path, "autoswitch.weeklyThreshold", "80") == 80.0
        loaded = load_settings(tmp_path)
        assert (loaded.threshold, loaded.weekly_threshold) == (90.0, 80.0)

    def test_cli_override_and_anchor(self):
        merged = merged_with_cli(
            AutoSwitchSettings(weekly_threshold=95.0), _args(weekly_threshold=97.0)
        )
        assert merged.weekly_threshold == 97.0
        # --threshold alone leaves a configured weekly line in force (the
        # #355 anchor bug class: both lines come from the one settings object).
        merged = merged_with_cli(
            AutoSwitchSettings(threshold=90.0, weekly_threshold=97.0),
            _args(threshold=85.0),
        )
        assert (merged.threshold, merged.weekly_threshold) == (85.0, 97.0)

    def test_cli_value_is_clamped(self):
        merged = merged_with_cli(AutoSwitchSettings(), _args(weekly_threshold=970.0))
        assert merged.weekly_threshold == 99.9


def test_legacy_ui_language_key_is_ignored(tmp_path: Path, caplog):
    (tmp_path / "settings.json").write_text(json.dumps({"ui": {"language": "de", "theme": "light"}}))
    with caplog.at_level(logging.WARNING):
        assert load_ui_settings(tmp_path) == UiSettings(theme="light")
    assert not caplog.records


def test_set_setting_waits_for_the_lock_and_keeps_the_other_writers_change(tmp_path):
    import threading

    from ccswap.settings import set_setting, settings_lock, settings_path

    lock = settings_lock(tmp_path)
    assert lock.acquire()
    writer = threading.Thread(target=set_setting, args=(tmp_path, "ui.theme", "light"))
    writer.start()
    writer.join(0.3)
    assert writer.is_alive()  # blocked behind the held lock
    # The lock holder's own write, which a stale read-modify-write would drop.
    settings_path(tmp_path).write_text(json.dumps({"autoswitch": {"threshold": 80}}))
    lock.release()
    writer.join(5)
    raw = json.loads(settings_path(tmp_path).read_text())
    assert raw["autoswitch"]["threshold"] == 80 and raw["ui"]["theme"] == "light"


def _local(root: Path) -> Path:
    return root / "settings.local.json"


class TestLocalOverlay:
    """``settings.local.json`` is opt-in: until someone creates it,
    settings.json is the only file; once it exists it overrides settings.json
    and takes every write."""

    def test_without_an_overlay_nothing_creates_one(self, tmp_path: Path):
        assert settings_write_path(tmp_path) == settings_path(tmp_path)
        set_setting(tmp_path, "autoswitch.threshold", "80")
        assert not _local(tmp_path).exists()
        assert json.loads(settings_path(tmp_path).read_text())["autoswitch"] == {
            "threshold": 80.0
        }

    @pytest.mark.parametrize(
        "base, local, merged",
        [
            ({"a": {"k": 1, "j": 2}}, {"a": {"k": 3}}, {"a": {"k": 3, "j": 2}}),
            ({"x": [1], "y": 1}, {"x": [2]}, {"x": [2], "y": 1}),
            ({"a": {"k": 1}}, {"a": 5}, {"a": 5}),
            ({}, {"a": {"k": 1}}, {"a": {"k": 1}}),
        ],
    )
    def test_reads_see_local_over_base(self, tmp_path: Path, base, local, merged):
        settings_path(tmp_path).write_text(json.dumps(base))
        _local(tmp_path).write_text(json.dumps(local))
        assert _read_raw(settings_path(tmp_path)) == merged

    @pytest.mark.parametrize(
        "write",
        [
            lambda root: set_setting(root, "autoswitch.threshold", "70"),
            lambda root: save_settings(root, AutoSwitchSettings(threshold=70.0)),
        ],
        ids=["set", "save"],
    )
    def test_with_an_overlay_writes_go_to_it_alone(self, tmp_path: Path, write):
        settings_path(tmp_path).write_text(json.dumps({"autoswitch": {"threshold": 80}}))
        before = settings_path(tmp_path).read_bytes()
        _local(tmp_path).write_text("{}")
        assert settings_write_path(tmp_path) == _local(tmp_path)
        write(tmp_path)
        assert settings_path(tmp_path).read_bytes() == before
        assert json.loads(_local(tmp_path).read_text())["autoswitch"]["threshold"] == 70.0
        assert load_settings(tmp_path).threshold == 70.0

    def test_unset_with_an_overlay_shows_the_base_value(self, tmp_path: Path):
        before = json.dumps({"autoswitch": {"threshold": 80}})
        settings_path(tmp_path).write_text(before)
        _local(tmp_path).write_text(json.dumps({"autoswitch": {"threshold": 70}}))
        assert unset_setting(tmp_path, "autoswitch.threshold") is True
        assert "autoswitch" not in json.loads(_local(tmp_path).read_text())
        assert settings_path(tmp_path).read_text() == before
        _, value, is_set = next(
            row for row in effective_settings(tmp_path) if row[0].dotted == "autoswitch.threshold"
        )
        assert (value, is_set) == (80.0, True)

    def test_unset_of_a_key_only_the_base_sets_writes_nothing(self, tmp_path: Path):
        settings_path(tmp_path).write_text(json.dumps({"autoswitch": {"threshold": 80}}))
        _local(tmp_path).write_text("{}")
        assert unset_setting(tmp_path, "autoswitch.threshold") is False
        assert _local(tmp_path).read_text() == "{}"

    def test_a_bool_equal_to_the_base_literal_still_lands(self, tmp_path: Path):
        """Python reads ``1 == True``; a write must not compare values."""
        settings_path(tmp_path).write_text(json.dumps({"usage": {"headerProbe": 1}}))
        _local(tmp_path).write_text("{}")
        value = set_setting(tmp_path, "usage.headerProbe", "true")
        assert json.loads(_local(tmp_path).read_text())["usage"]["headerProbe"] is value
        assert next(
            v for s, v, _ in effective_settings(tmp_path) if s.dotted == "usage.headerProbe"
        ) is value

    @pytest.mark.parametrize("body", ["", " \n"], ids=["touched", "whitespace"])
    def test_an_empty_local_file_is_an_empty_overlay(
        self, tmp_path: Path, caplog, body
    ):
        """``touch settings.local.json`` is the natural way to opt in."""
        settings_path(tmp_path).write_text(json.dumps({"autoswitch": {"threshold": 80}}))
        before = settings_path(tmp_path).read_bytes()
        _local(tmp_path).write_text(body)
        with caplog.at_level(logging.WARNING):
            assert load_settings(tmp_path).threshold == 80.0
        assert not caplog.records
        set_setting(tmp_path, "autoswitch.threshold", "70")
        assert json.loads(_local(tmp_path).read_text())["autoswitch"]["threshold"] == 70.0
        assert settings_path(tmp_path).read_bytes() == before

    def test_a_dangling_local_link_still_takes_the_write(self, tmp_path: Path):
        _local(tmp_path).symlink_to(tmp_path / "gone" / "settings.local.json")
        assert settings_write_path(tmp_path) == _local(tmp_path)

    def test_corrupt_local_degrades_reads_and_refuses_writes(self, tmp_path: Path):
        settings_path(tmp_path).write_text(json.dumps({"autoswitch": {"threshold": 80}}))
        _local(tmp_path).write_text("{not json")
        assert load_settings(tmp_path).threshold == 80.0
        with pytest.raises(ConfigError, match="not valid JSON"):
            set_setting(tmp_path, "autoswitch.cooldownSeconds", "600")
        assert _local(tmp_path).read_text() == "{not json"


class TestRefreshAheadMinutes:
    """`refresh_ahead_minutes`: off unless set; 10 to 240 minutes."""

    def test_defaults_to_off(self, tmp_path: Path):
        assert AutoSwitchSettings().refresh_ahead_minutes is None
        assert load_settings(tmp_path).refresh_ahead_minutes is None

    @pytest.mark.parametrize(
        "raw,expected",
        [("30", 30.0), ("5", 10.0), ("999", 240.0), ("0", None), ("-3", None),
         ('"banana"', None), ("null", None)],
    )
    def test_load_clamps_and_zero_means_off(self, tmp_path: Path, raw, expected):
        settings_path(tmp_path).write_text(
            '{"autoswitch": {"refreshAheadMinutes": %s}}' % raw
        )
        assert load_settings(tmp_path).refresh_ahead_minutes == expected

    def test_set_validates_and_unset_clears(self, tmp_path: Path):
        with pytest.raises(ConfigError, match="between 10 and 240"):
            set_setting(tmp_path, "autoswitch.refreshAheadMinutes", "5")
        assert set_setting(tmp_path, "autoswitch.refreshAheadMinutes", "30") == 30.0
        assert load_settings(tmp_path).refresh_ahead_minutes == 30.0
        assert unset_setting(tmp_path, "autoswitch.refreshAheadMinutes") is True
        assert load_settings(tmp_path).refresh_ahead_minutes is None


class TestWeeklyCaps:
    def test_a_leading_zero_names_the_same_slot(self):
        from ccswap.settings import weekly_cap_map

        assert weekly_cap_map("03=60, 5=80") == {"3": 60.0, "5": 80.0}

    def test_a_non_ascii_digit_is_refused_and_skipped(self, tmp_path: Path):
        from ccswap.settings import set_setting, weekly_cap_map

        assert weekly_cap_map("\u00b2=60, 3=70") == {"3": 70.0}
        with pytest.raises(ConfigError, match="slot number"):
            set_setting(tmp_path, "autoswitch.weeklyCaps", "\u00b2=60")

    def test_slot_pairs_are_saved_and_loaded(self, tmp_path: Path):
        from ccswap.settings import load_settings, set_setting

        assert set_setting(tmp_path, "autoswitch.weeklyCaps", "3=60, 5=80")
        assert load_settings(tmp_path).weekly_caps == "3=60,5=80"

    @pytest.mark.parametrize("value, message", [
        ("work=60", "slot number"),
        ("3=150", "between"),
        ("3", "Name=PCT pairs"),
    ])
    def test_bad_values_are_refused(self, tmp_path: Path, value, message):
        from ccswap.exceptions import ConfigError
        from ccswap.settings import set_setting

        with pytest.raises(ConfigError, match=message):
            set_setting(tmp_path, "autoswitch.weeklyCaps", value)


class TestSpendSettings:
    def test_credit_fallback_allow_unlimited_opt_in_is_off_by_default(self, tmp_path: Path):
        from ccswap.settings import AutoSwitchSettings, load_settings, set_setting, settings_path

        assert AutoSwitchSettings().credit_fallback_allow_unlimited is False
        assert load_settings(tmp_path).credit_fallback_allow_unlimited is False

        # Non-bool truthy values must not silently opt into uncapped overage.
        settings_path(tmp_path).write_text(
            '{"autoswitch": {"creditFallbackAllowUnlimited": 1}}', encoding="utf-8"
        )
        assert load_settings(tmp_path).credit_fallback_allow_unlimited is False

        set_setting(tmp_path, "autoswitch.creditFallbackAllowUnlimited", "true")
        assert load_settings(tmp_path).credit_fallback_allow_unlimited is True

    def test_spend_step_usd_setting_roundtrip(self, tmp_path: Path):
        from ccswap.settings import load_notify_settings, set_setting

        set_setting(tmp_path, "notify.spendStepUsd", "10")
        assert load_notify_settings(tmp_path).spend_step_usd == 10.0


class TestFailClosedRunSettings:
    def test_run_fail_closed_and_reserve_settings_roundtrip(self, tmp_path: Path):
        from ccswap.settings import load_run_settings, set_setting

        set_setting(tmp_path, "run.failClosed", "true")
        set_setting(tmp_path, "run.reservePercent5h", "12.5")
        set_setting(tmp_path, "run.reservePercent7d", "3.5")

        run_cfg = load_run_settings(tmp_path)
        assert run_cfg.fail_closed is True
        assert run_cfg.reserve_percent_5h == 12.5
        assert run_cfg.reserve_percent_7d == 3.5
