"""Tests for ``ccswap codex check``, the Codex credit-spend gate."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from ccswap import cli, codex_gate
from ccswap.models import AccountSnapshot, AccountsSnapshot
from ccswap.settings import AutoSwitchSettings
from ccswap.usage_store import UsageEntry

NOW = 10_000.0


def _usage(weekly=None, five_hour=None, **extra) -> dict:
    usage = dict(extra)
    if weekly is not None:
        usage["weekly"] = {"pct": weekly}
    if five_hour is not None:
        usage["five_hour"] = {"pct": five_hour}
    return usage


class FakeSwitcher:
    def __init__(self, tmp_path: Path, *, accounts=None, active="1", fetched=None,
                 fetch_error=None):
        self.backup_dir = tmp_path
        self.provider_dir = tmp_path / "codex"
        self.accounts = {"1": {"email": "a@example.com", "usageGeneration": "g"}} \
            if accounts is None else accounts
        self.active = active
        self.fetched = fetched
        self.fetch_error = fetch_error
        self.fetches: list = []
        self.switch_during_fetch = None

    def managed_accounts(self):
        return self.accounts

    def current_account_number(self):
        if self.switch_during_fetch is not None and self.fetches:
            return self.switch_during_fetch
        return self.active

    def accounts_snapshot(self, fetch=None):
        self.fetches.append(fetch)
        if self.fetch_error is not None:
            raise self.fetch_error
        entry = self.fetched or UsageEntry(last_error="network")
        account = AccountSnapshot(
            number="1", email="a@example.com", org_name="Codex", org_uuid="1",
            is_active=True, kind="oauth", switchable=True, usage=entry,
        )
        return AccountsSnapshot("1", (account,), taken_at=0)


def _check(switcher, stored: UsageEntry):
    with patch("ccswap.codex_usage_store.read_usage", return_value=stored):
        return codex_gate.check(switcher, AutoSwitchSettings(), now=NOW)


def _stored(usage, age):
    return UsageEntry(last_good=usage, fetched_at=NOW - age, age_s=age)


@pytest.mark.parametrize(("usage", "code", "words"), [
    (_usage(weekly=50, five_hour=10), 0, "quota left"),
    (_usage(weekly=98, five_hour=10), 75, "weekly quota is 98% used"),
    (_usage(weekly=40, five_hour=99.5), 75, "5-hour quota"),
    (_usage(weekly=97.9), 0, "quota left"),
    (_usage(weekly=60, credits={"has_credits": True, "balance": 66130},
            credit_allowance={"remaining": 0}), 75, "credits"),
    (_usage(weekly=60, credit_allowance={"remaining": 0}), 0, "quota left"),
    (_usage(credits={"has_credits": True, "balance": 5}), 69, "no Codex quota reading"),
    (None, 69, "no Codex quota reading"),
])
def test_decide(usage, code, words):
    decision = codex_gate.decide(usage)
    assert decision.code == code
    assert words in decision.reason


def test_fresh_snapshot_decides_without_fetching(tmp_path):
    switcher = FakeSwitcher(tmp_path)
    decision = _check(switcher, _stored(_usage(weekly=50), age=200))
    assert decision.code == 0
    assert switcher.fetches == []
    assert decision.account == {"number": 1, "email": "a@example.com"}
    assert decision.reading_age == 200


def test_stale_snapshot_fetches_once_and_uses_the_new_reading(tmp_path):
    fetched = UsageEntry(last_good=_usage(weekly=99), fetched_at=NOW, age_s=0.0)
    switcher = FakeSwitcher(tmp_path, fetched=fetched)
    decision = _check(switcher, _stored(_usage(weekly=10), age=10_000))
    assert switcher.fetches == [{"1"}]
    assert decision.code == 75


@pytest.mark.parametrize("error", [None, OSError("read-only file system")])
def test_stale_snapshot_with_failed_fetch_fails_closed(tmp_path, error):
    switcher = FakeSwitcher(tmp_path, fetch_error=error)
    decision = _check(switcher, _stored(_usage(weekly=10), age=10_000))
    assert decision.code == 69


@pytest.mark.parametrize(("accounts", "active", "words"), [
    ({}, None, "ccswap codex add"),
    (None, "7", "not a managed account"),
])
def test_unmanaged_login_fails_closed(tmp_path, accounts, active, words):
    decision = _check(FakeSwitcher(tmp_path, accounts=accounts, active=active), UsageEntry())
    assert decision.code == 69
    assert words in decision.reason


def test_login_switched_during_the_fetch_fails_closed(tmp_path):
    fetched = UsageEntry(last_good=_usage(weekly=10), fetched_at=NOW, age_s=0.0)
    switcher = FakeSwitcher(
        tmp_path, fetched=fetched,
        accounts={"1": {"email": "a@example.com"}, "2": {"email": "b@example.com"}},
    )
    switcher.switch_during_fetch = "2"
    decision = _check(switcher, _stored(_usage(weekly=10), age=10_000))
    assert decision.code == 69
    assert "changed during the check" in decision.reason


def test_trust_window_follows_the_auto_interval_up_to_the_stale_limit():
    assert codex_gate.trust_window(AutoSwitchSettings(interval_seconds=30)) == (
        30 + codex_gate.SERVE_TTL_S + 60
    )
    assert codex_gate.trust_window(AutoSwitchSettings(interval_seconds=3600)) == (
        codex_gate.STALE_OK_S
    )


def test_long_auto_interval_does_not_trust_an_old_snapshot(tmp_path):
    fetched = UsageEntry(last_good=_usage(weekly=99), fetched_at=NOW, age_s=0.0)
    switcher = FakeSwitcher(tmp_path, fetched=fetched)
    with patch("ccswap.codex_usage_store.read_usage",
               return_value=_stored(_usage(weekly=10), age=1800)):
        decision = codex_gate.check(
            switcher, AutoSwitchSettings(interval_seconds=3600), now=NOW
        )
    assert switcher.fetches == [{"1"}]
    assert decision.code == 75


@pytest.mark.parametrize(("allowance", "credits", "code"), [
    ({"limit_reached": True}, {"has_credits": True, "balance": 5.0}, 75),
    ({"remaining": 0.0, "limit": 500.0}, {"unlimited": True}, 75),
    ({"remaining": 120.0, "limit": 500.0}, {"has_credits": True, "balance": 5.0}, 0),
])
def test_disk_snapshot_round_trip_decides_like_the_fetch(tmp_path, allowance, credits, code):
    """What ``codex auto`` writes to usage-N.json and the gate reads back
    must reach the same verdict as the live reading it came from."""
    from ccswap.codex_usage_store import _snapshot, read_usage

    usage = {"weekly": {"pct": 60.0}, "five_hour": {"pct": 5.0},
             "credits": credits, "credit_allowance": allowance}
    record = {"schemaVersion": 1, "number": 1, "slotGeneration": "g",
              **_snapshot(UsageEntry(last_good=usage, fetched_at=NOW), NOW), "lastError": None}
    (tmp_path / "usage-1.json").write_text(json.dumps(record))
    entry = read_usage(tmp_path, "1", {"usageGeneration": "g"}, NOW)
    assert codex_gate.decide(entry.last_good).code == codex_gate.decide(usage).code == code


def _run_cli(argv, decision, capsys):
    with patch("ccswap.codex_gate.check", return_value=decision), \
         patch.object(sys, "argv", ["ccswap", "codex", "check", *argv]):
        with pytest.raises(SystemExit) as exited:
            cli.main()
    return exited.value.code, capsys.readouterr()


def test_cli_json_shape_and_exit_code(temp_home, capsys):
    decision = codex_gate.decide(
        _usage(weekly=99, five_hour=5, credits={"balance": 12.5}),
        account={"number": 1, "email": "a@example.com"}, age=3.0,
    )
    code, out = _run_cli(["--json"], decision, capsys)
    assert code == 75
    assert json.loads(out.out) == {
        "allowed": False,
        "reason": decision.reason,
        "account": {"number": 1, "email": "a@example.com"},
        "weeklyUsed": 99.0,
        "fiveHourUsed": 5.0,
        "creditsBalance": 12.5,
        "readingAge": 3.0,
    }


def test_cli_human_refusal_goes_to_stderr(temp_home, capsys):
    code, out = _run_cli([], codex_gate.decide(_usage(weekly=100)), capsys)
    assert code == 75
    assert out.out == ""
    assert "Codex refused: Codex weekly quota is 100% used" in out.err


def test_override_logs_and_notifies_every_time_without_changing_the_exit(
    temp_home, capsys
):
    from ccswap.paths import get_backup_root

    root = get_backup_root()
    root.mkdir(parents=True, exist_ok=True)
    (root / "settings.json").write_text(json.dumps({
        "schemaVersion": 1, "notify": {"command": "true"},
    }))
    sent = []
    decision = codex_gate.decide(_usage(weekly=100), account={"number": 1, "email": "a@x"})
    with patch("ccswap.notify.EventNotifier.handle", lambda self, e: sent.append(e)):
        for _ in range(2):
            code, _ = _run_cli(["--override"], decision, capsys)
            assert code == 75
    lines = (root / "codex" / codex_gate.OVERRIDE_LOG).read_text().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["weeklyUsed"] == 100.0
    assert [e.kind for e in sent] == ["codex-credit-override"] * 2
    from ccswap import notify
    assert "codex-credit-override" not in notify._REPEATING


def test_override_past_an_unknown_reading_is_recorded_too(temp_home, capsys):
    from ccswap.paths import get_backup_root

    code, _ = _run_cli(["--override"], codex_gate.decide(None), capsys)
    assert code == 69
    log = get_backup_root() / "codex" / codex_gate.OVERRIDE_LOG
    assert json.loads(log.read_text())["reason"] == "no Codex quota reading"


def test_override_on_an_allowed_launch_records_nothing(temp_home, capsys):
    from ccswap.paths import get_backup_root

    code, _ = _run_cli(["--override"], codex_gate.decide(_usage(weekly=5)), capsys)
    assert code == 0
    assert not (get_backup_root() / "codex" / codex_gate.OVERRIDE_LOG).exists()
