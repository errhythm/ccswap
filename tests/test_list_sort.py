"""``ccswap list --sort``: accounts ordered by their next reset, per provider."""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from ccswap import agy, cli, codex
from ccswap.poll_policy import reset_sort_key
from ccswap.switcher import ClaudeAccountSwitcher
from ccswap.usage_store import UsageEntry

NOW = 1_900_000_000.0


def _at(hours: float) -> str:
    return datetime.fromtimestamp(NOW + hours * 3600, timezone.utc).isoformat()


def _usage(five_h: float | None, week_h: float | None, weekly_key: str = "seven_day") -> dict:
    usage = {}
    if five_h is not None:
        usage["five_hour"] = {"pct": 10.0, "resets_at": _at(five_h)}
    if week_h is not None:
        usage[weekly_key] = {"pct": 10.0, "resets_at": _at(week_h)}
    return usage


class TestResetSortKey:
    windows = [("5h", 10.0, _at(3)), ("Weekly", 10.0, _at(1)), ("Fable", 5.0, _at(0.5))]

    def test_reset_takes_the_soonest_account_window(self):
        assert reset_sort_key(self.windows, "reset", NOW) == NOW + 3600

    def test_7d_matches_weekly_and_5h_only_its_own(self):
        assert reset_sort_key(self.windows, "7d", NOW) == NOW + 3600
        assert reset_sort_key(self.windows, "5h", NOW) == NOW + 3 * 3600

    def test_past_or_missing_resets_sort_last(self):
        assert reset_sort_key([("5h", 1.0, _at(-1)), ("7d", 1.0, None)], "reset", NOW) == float("inf")
        assert reset_sort_key([], "reset", NOW) == float("inf")


@pytest.mark.parametrize("sort, order", [("reset", [3, 1, 2]), ("5h", [3, 2, 1]), ("7d", [1, 2, 3])])
def test_claude_list_sorts_by_next_reset(temp_home, mock_claude_config, sample_sequence_data, sort, order):
    sample_sequence_data["accounts"]["3"] = {**sample_sequence_data["accounts"]["2"], "email": "c@x.com"}
    switcher = ClaudeAccountSwitcher()
    switcher._setup_directories()
    switcher._write_json(switcher.sequence_file, sample_sequence_data)
    entries = {
        "1": UsageEntry(last_good=_usage(5, 2)),
        "2": UsageEntry(last_good=_usage(4, 30)),
        "3": UsageEntry(last_good=_usage(1, 50)),
    }
    infos = [(int(n), f"{n}@x.com", "", "", n == "1", "", "") for n in ("1", "2", "3")]
    with patch.object(switcher, "_build_accounts_info", return_value=infos), \
         patch.object(switcher, "_collect_usage_entries", return_value=entries), \
         patch.object(switcher, "_plans_for_pass", return_value={}), \
         patch.object(switcher._usage_store, "clock", return_value=NOW):
        payload = switcher.list_accounts(json_output=True, sort=sort)
    assert [a["number"] for a in payload["accounts"]] == order


def test_codex_list_sorts_by_next_reset(tmp_path, monkeypatch):
    switcher = codex.CodexAccountSwitcher.__new__(codex.CodexAccountSwitcher)
    switcher.provider_dir = tmp_path
    accounts = {n: {"email": f"{n}@x.com", "authMode": "chatgpt"} for n in ("1", "2", "3")}
    monkeypatch.setattr(switcher, "_read_sequence", lambda: {"accounts": accounts})
    monkeypatch.setattr(switcher, "current_account_number", lambda: "1")
    monkeypatch.setattr(switcher, "_account_plan", lambda *a: "plus")
    monkeypatch.setattr(switcher, "_session_status", lambda n: {})
    usage = {"1": _usage(None, 40, "weekly"), "2": _usage(None, 3, "weekly"), "3": None}
    monkeypatch.setattr(codex, "read_usage", lambda d, n, a, now: UsageEntry(last_good=usage[n]))
    monkeypatch.setattr(codex.time, "time", lambda: NOW)

    assert [a["number"] for a in switcher.list_payload()["accounts"]] == [1, 2, 3]
    assert [a["number"] for a in switcher.list_payload("7d")["accounts"]] == [2, 1, 3]


def test_agy_list_sorts_by_next_reset(monkeypatch):
    def account(number, hours):
        scoped = [{"group": "Gemini Models", "window": "weekly", "pct": 5.0, "resets_at": _at(hours)}]
        return SimpleNamespace(number=number, email=f"{number}@x.com", is_active=False,
                               usage=UsageEntry(last_good={"scoped": scoped}))

    switcher = agy.AgyAccountSwitcher.__new__(agy.AgyAccountSwitcher)
    snapshot = SimpleNamespace(active_number=None, accounts=(account("1", 9), account("2", 2)))
    monkeypatch.setattr(switcher, "accounts_snapshot", lambda: snapshot)
    monkeypatch.setattr(agy.time, "time", lambda: NOW)

    assert [a["number"] for a in switcher.list_payload("reset")["accounts"]] == [2, 1]


def test_sort_requires_list(capsys):
    with patch.object(sys, "argv", ["ccswap", "--sort", "reset", "--status"]):
        with pytest.raises(SystemExit) as excinfo:
            cli.main()
    assert excinfo.value.code == 2
    assert "--sort can only be used with 'list'" in capsys.readouterr().err
