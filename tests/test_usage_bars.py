"""Usage bars in list/status rows: colour terminals only, off by a setting."""

import json
import re
from pathlib import Path

import pytest

from ccswap import printer
from ccswap.quota_display import QuotaDirection, QuotaDisplay
from ccswap.settings import load_ui_settings, set_setting, settings_path

ANSI = re.compile(r"\x1b\[[0-9;]*m")


@pytest.fixture
def color(monkeypatch):
    monkeypatch.setattr(printer, "_colors_enabled", True)


@pytest.fixture
def plain(monkeypatch):
    monkeypatch.setattr(printer, "_colors_enabled", False)


def test_bar_fills_and_colours_by_severity(color):
    for used, code in ((22, "\033[32m"), (75, "\033[33m"), (95, "\033[31m")):
        out = QuotaDisplay().cell(used, width=3)
        assert code in out
    assert ANSI.sub("", QuotaDisplay().cell(22, width=3)).endswith("━━────────")
    assert ANSI.sub("", QuotaDisplay().cell(0, width=3)).endswith("──────────")
    assert ANSI.sub("", QuotaDisplay().cell(0.4, width=3)).endswith("━─────────")  # never looks empty


def test_remaining_fills_with_remaining_but_colours_by_used(color):
    out = QuotaDisplay(QuotaDirection.REMAINING).cell(95, width=3)
    assert "\033[31m" in out
    assert ANSI.sub("", out).endswith("━─────────")  # 5% left


def test_unknown_pct_gets_no_bar(color):
    assert QuotaDisplay().cell(None, width=3) == QuotaDisplay().label(None, width=3)


def test_restores_muted_after_the_bar(color):
    assert QuotaDisplay().cell(22).endswith(printer._pal("muted"))


@pytest.mark.parametrize("used", [0, 22, 75, 100])
def test_no_colour_output_is_the_old_text(plain, used):
    mode = QuotaDisplay()
    assert mode.cell(used, width=3) == mode.label(used, width=3)


def test_bars_off_is_the_old_text(color):
    mode = QuotaDisplay(bars=False)
    assert mode.cell(75, width=3) == mode.label(75, width=3)


def test_no_color_env_and_pipe_disable_colour(monkeypatch):
    monkeypatch.setattr(printer, "_colors_enabled", None)
    monkeypatch.setenv("NO_COLOR", "1")
    assert QuotaDisplay().cell(75) == QuotaDisplay().label(75)
    monkeypatch.setattr(printer, "_colors_enabled", None)
    monkeypatch.delenv("NO_COLOR")
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    assert QuotaDisplay().cell(75) == QuotaDisplay().label(75)  # pytest stdout is not a tty


def test_usage_rows_carry_the_bar_only_with_colour(color):
    from ccswap.switcher import _usage_rows

    usage = {"five_hour": {"pct": 22.0, "resets_at": "2999-01-01T00:00:00Z"}}
    rows = dict(_usage_rows(usage))
    assert "━" in rows["5h"]
    printer._colors_enabled = False
    assert "━" not in dict(_usage_rows(usage))["5h"]


def test_setting_round_trips_and_feeds_display(tmp_path: Path):
    assert load_ui_settings(tmp_path).usage_bars is True
    assert load_ui_settings(tmp_path).effective_quota_display.bars is True
    assert set_setting(tmp_path, "ui.usageBars", "off") is False
    assert load_ui_settings(tmp_path).effective_quota_display.bars is False
    settings_path(tmp_path).write_text(json.dumps({"ui": {"usageBars": "nope"}}))
    assert load_ui_settings(tmp_path).usage_bars is True
