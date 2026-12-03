"""Usage history rows, retention, projection and the three stores' write points.

Synthetic accounts and clocks only; nothing touches the real backup directory.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ccswap import cli, codex, codex_usage_store, usage_history
from ccswap.settings import set_setting
from ccswap.usage_store import FetchRecord, UsageStore
from tests.test_agy import provider, two_accounts  # noqa: F401  (fixture + helper)
from tests.test_codex import _auth_with_plan, _write_live, switcher  # noqa: F401

NOW = datetime(2027, 1, 15, 12, tzinfo=timezone.utc).timestamp()
DAY = 86400.0
USAGE = {
    "five_hour": {"pct": 10.0, "resets_at": "2027-01-15T15:00:00Z"},
    "seven_day": {"pct": 40.0, "resets_at": "2027-01-20T00:00:00Z"},
}


def _rows(directory: Path) -> list[dict]:
    return [json.loads(line) for path in sorted(directory.glob("usage-*.jsonl"))
            for line in path.read_text().splitlines()]


def _record(root: Path, usage=USAGE, now=NOW, prev=None, ident="id-1", number=1):
    return usage_history.record(root, "claude", number, ident, usage, now, prev)


def test_row_on_change_and_heartbeat_only(tmp_path):
    assert _record(tmp_path, prev=None)
    assert not _record(tmp_path, now=NOW + 60, prev=NOW)  # same windows, too soon
    changed = {**USAGE, "seven_day": {**USAGE["seven_day"], "pct": 41.0}}
    assert _record(tmp_path, changed, now=NOW + 120, prev=NOW + 60)
    assert not _record(tmp_path, changed, now=NOW + 3600)
    assert _record(tmp_path, changed, now=NOW + 120 + usage_history.HEARTBEAT_S)
    rows = _rows(tmp_path / "history")
    assert [r["t"] for r in rows] == [NOW, NOW + 120, NOW + 120 + usage_history.HEARTBEAT_S]
    assert rows[1]["prev"] == NOW + 60
    assert rows[0] == {
        "t": NOW, "provider": "claude", "account": 1, "id": "id-1", "prev": None,
        "windows": {"5h": {"pct": 10.0, "resets_at": "2027-01-15T15:00:00+00:00"},
                    "7d": {"pct": 40.0, "resets_at": "2027-01-20T00:00:00+00:00"}},
    }


def test_reset_jitter_is_not_a_change_and_keeps_one_cycle(tmp_path):
    # The usage endpoint returns resets_at with sub-second jitter (see switcher.py, #161).
    for i, pct in enumerate((10.0, 10.0, 10.0, 16.0, 22.0)):
        jittered = {"seven_day": {"pct": pct, "resets_at": f"2027-01-20T00:00:00.{i}3{i}93Z"}}
        _record(tmp_path, jittered, now=NOW + i * 3600, prev=None)
    rows = _rows(tmp_path / "history")
    assert [r["windows"]["7d"]["pct"] for r in rows] == [10.0, 16.0, 22.0]
    (p,) = usage_history.project(rows, NOW + 4 * 3600)
    assert p["ratePctPerDay"] == pytest.approx(12 / (4 / 24))


def test_reset_jitter_across_a_minute_boundary_is_one_window(tmp_path):
    # Codex resets land on any second; a few seconds of jitter can cross :30 and round apart.
    for i, (pct, reset) in enumerate(((10.0, "29.8"), (10.0, "30.3"), (16.0, "29.9"), (22.0, "30.4"))):
        jittered = {"seven_day": {"pct": pct, "resets_at": f"2027-01-20T00:00:{reset}Z"}}
        _record(tmp_path, jittered, now=NOW + i * 3600, prev=None)
    rows = _rows(tmp_path / "history")
    assert [r["windows"]["7d"]["pct"] for r in rows] == [10.0, 16.0, 22.0]
    (p,) = usage_history.project(rows, NOW + 3 * 3600)
    assert p["ratePctPerDay"] == pytest.approx(12 / (3 / 24))


def test_each_account_has_its_own_last_row(tmp_path):
    assert _record(tmp_path, ident="a", number=1)
    assert _record(tmp_path, ident="b", number=2)
    assert not _record(tmp_path, ident="a", number=1, now=NOW + 5)


def test_file_and_dir_are_owner_only(tmp_path):
    _record(tmp_path)
    if os.name == "posix":
        assert (tmp_path / "history").stat().st_mode & 0o077 == 0
        assert next((tmp_path / "history").glob("*.jsonl")).stat().st_mode & 0o077 == 0


def test_disabled_setting_writes_nothing(tmp_path):
    set_setting(tmp_path, "history.enabled", "false")
    assert not _record(tmp_path)
    assert not (tmp_path / "history").exists()


def test_usage_without_windows_writes_nothing(tmp_path):
    assert not _record(tmp_path, {"rejected": {"resets_at": "x"}})
    assert not _record(tmp_path, {"five_hour": {"pct": None}})


def test_retention_drops_whole_old_months(tmp_path):
    directory = tmp_path / "history"
    directory.mkdir()
    for name in ("usage-2025-01.jsonl", "usage-2026-02.jsonl", "usage-2026-12.jsonl"):
        (directory / name).write_text("{}\n")
    (directory / "notes.txt").write_text("keep")
    set_setting(tmp_path, "history.retentionDays", "60")
    assert _record(tmp_path)
    assert sorted(p.name for p in directory.iterdir()) == [
        "notes.txt", "usage-2026-12.jsonl", "usage-2027-01.jsonl"]


def test_failures_never_raise(tmp_path, monkeypatch):
    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(usage_history.os, "open", boom)
    assert _record(tmp_path) is False
    monkeypatch.undo()
    blocked = tmp_path / "blocked"
    blocked.mkdir()
    (blocked / "history").write_text("a file where the dir should be")
    assert _record(blocked) is False


def test_rows_hold_no_email(tmp_path):
    assert usage_history.stable_id("someone@example.com") != "someone@example.com"
    assert "@" not in usage_history.stable_id("")
    assert usage_history.stable_id("acct-123") == "acct-123"


def test_claude_store_records_on_record_and_adopt(tmp_path):
    now = [NOW]
    store = UsageStore(tmp_path / "cache", clock=lambda: now[0], history_root=tmp_path)
    ident = {"1": ("a@example.com", "org-1")}
    store.record({"1": FetchRecord(usage=USAGE)}, ident)
    store.record({"1": FetchRecord(error="http-429")}, ident)  # failures leave no row
    other = {**USAGE, "seven_day": {**USAGE["seven_day"], "pct": 55.0}}
    now[0] = NOW + 3600
    store.adopt({"1": (other, 100.0)}, ident)  # a reading already 100 s old
    rows = _rows(tmp_path / "history")
    assert [r["windows"]["7d"]["pct"] for r in rows] == [40.0, 55.0]
    assert rows[1]["t"] == NOW + 3600 - 100  # dated when it was fetched, not when adopted
    assert rows[1]["prev"] == rows[0]["t"]
    assert "example.com" not in json.dumps(rows)


def test_claude_store_without_history_root_records_nothing(tmp_path):
    store = UsageStore(tmp_path / "cache")
    store.record({"1": FetchRecord(usage=USAGE)}, {"1": ("a@example.com", "")})
    assert not (tmp_path / "history").exists()


def test_codex_store_records(switcher, monkeypatch):  # noqa: F811
    instance, home = switcher
    auth = _auth_with_plan("one@example.com", "synthetic-account-id", "plus")
    _write_live(home, auth)
    instance.add_account(assume_yes=True)
    monkeypatch.setattr(codex.time, "time", lambda: NOW)
    monkeypatch.setattr(codex_usage_store.time, "time", lambda: NOW)
    account = instance._read_sequence()["accounts"]["1"]
    usage = {"weekly": {"pct": 42.0, "resets_at": "2027-01-22T08:00:00Z"},
             "five_hour": {"pct": 12.5, "resets_at": "2027-01-15T13:00:00Z"}}
    # Measured before a sleep, published after it: the row keeps the measurement time.
    entry = codex_usage_store.UsageEntry(last_good=usage, fetched_at=NOW - 600)
    codex_usage_store.write_usage(instance, "1", account, entry, NOW)
    (row,) = _rows(instance.provider_dir / "history")
    assert row["t"] == NOW - 600
    assert row["provider"] == "codex" and len(row["id"]) == 16
    assert row["id"] == codex_usage_store.history_id(account)
    # A second seat in the same workspace gets its own id.
    seat = {**account, "email": "two@example.com"}
    assert codex_usage_store.history_id(seat) != row["id"]
    assert row["windows"]["7d"]["pct"] == 42.0
    assert "example.com" not in json.dumps(row)


def test_agy_store_records(provider):  # noqa: F811
    two_accounts(provider)
    provider.usage_status(json_output=True)
    rows = _rows(provider.backup_dir / "history")
    assert {r["account"] for r in rows} == {1, 2}
    assert all(r["provider"] == "agy" and len(r["id"]) == 16 for r in rows)
    assert "Gemini Models 7d" in rows[0]["windows"]
    assert "example.com" not in json.dumps(rows)


def _row(t, pct, resets="2027-01-20T00:00:00Z", account=1, provider="claude"):
    return {"t": t, "provider": provider, "account": account, "id": "x",
            "windows": {"7d": {"pct": pct, "resets_at": resets}}}


def test_render_says_unknown_for_a_missing_reset():
    projection = {"provider": "codex", "account": 1, "window": "7d", "pct": 40.0,
                  "readingAt": NOW, "resetsAt": None, "ratePctPerDay": None,
                  "hitsFullAt": None, "hitsBeforeReset": None, "points": [[NOW, 40.0]]}
    text = usage_history.render([projection], 7, NOW)
    assert "reset unknown" in text and "reset passed" not in text


def test_projection_math():
    # 20% -> 50% over 3 days = 10 %/day; the last 50% takes 5 days from the last reading.
    rows = [_row(NOW - 3 * DAY, 20), _row(NOW, 50)]
    (p,) = usage_history.project(rows, NOW)
    assert p["ratePctPerDay"] == pytest.approx(10.0)
    assert p["hitsFullAt"] == pytest.approx(NOW + 5 * DAY)
    # reset is 4.5 days out (2027-01-20T00:00Z), so it fills after the reset.
    assert p["hitsBeforeReset"] is False
    soon = usage_history.project([_row(NOW - DAY, 20, "2027-01-18T00:00:00Z"),
                                  _row(NOW, 50, "2027-01-18T00:00:00Z")], NOW)[0]
    assert soon["ratePctPerDay"] == pytest.approx(30.0)
    assert soon["hitsBeforeReset"] is True


def test_projection_ignores_readings_before_a_reset_and_flat_use():
    rows = [_row(NOW - 3 * DAY, 95, "2027-01-14T00:00:00Z"), _row(NOW - 2 * DAY, 5),
            _row(NOW, 5)]
    (p,) = usage_history.project(rows, NOW)
    assert p["ratePctPerDay"] == 0
    assert p["hitsFullAt"] is None
    assert usage_history.project([_row(NOW, 5)], NOW)[0]["ratePctPerDay"] is None


def test_history_command_json_and_text(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli.paths, "get_backup_root", lambda: tmp_path)
    monkeypatch.setattr("time.time", lambda: NOW)
    (tmp_path / "history").mkdir()
    rows = [_row(NOW - 2 * DAY, 10), _row(NOW - DAY, 30), _row(NOW, 50)]
    (tmp_path / "history" / "usage-2027-01.jsonl").write_text(
        "\n".join(json.dumps(r) for r in rows) + "\nnot json\n")
    cli._history_command(["--json", "--days", "3"])
    payload = json.loads(capsys.readouterr().out)
    assert len(payload["rows"]) == 3
    assert all("id" not in r for r in payload["rows"] + payload["projections"])
    (p,) = payload["projections"]
    assert p["ratePctPerDay"] == pytest.approx(20.0) and p["hitsBeforeReset"] is True
    assert "points" not in p
    cli._history_command(["--provider", "codex"])
    assert "No usage history" in capsys.readouterr().out
    cli._history_command([])
    out = capsys.readouterr().out
    assert "claude #1" in out and "20.0%/day" in out
    set_setting(tmp_path, "ui.quotaDisplay", "both")
    cli._history_command([])
    assert "50.0% used / 50.0% left" in capsys.readouterr().out
    set_setting(tmp_path, "ui.quotaDisplay", "none")
    cli._history_command([])
    hidden = capsys.readouterr().out
    assert "%" not in hidden and "resets in" in hidden and "full in" in hidden
    cli._history_command(["--json", "--days", "3"])
    assert json.loads(capsys.readouterr().out) == payload


def test_a_moved_account_keeps_one_series_under_its_new_slot():
    rows = [_row(NOW - 2 * DAY, 20, account=3), _row(NOW, 40, account=1)]  # same id "x"
    (p,) = usage_history.project(rows, NOW)
    assert p["account"] == 1 and p["ratePctPerDay"] == pytest.approx(10.0)
    assert len(p["points"]) == 2


def test_a_full_window_reads_full_not_flat():
    rows = [_row(NOW - DAY, 80), _row(NOW - 3600, 100), _row(NOW, 100)]
    (p,) = usage_history.project(rows, NOW)
    assert p["hitsFullAt"] == NOW - 3600 and p["hitsBeforeReset"] is True
    assert "full" in usage_history.render([p], 3, NOW)
    assert "not climbing" not in usage_history.render([p], 3, NOW)
