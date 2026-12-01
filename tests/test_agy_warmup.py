"""Antigravity five-hour warm-up, with no real agy process, store or request."""

from __future__ import annotations

import json
import subprocess
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from ccswap import agy, agy_warmup
from ccswap.agy_autoswitch import AgyAutoSwitchEngine
from ccswap.codex_autoswitch import CodexAutoSwitchEngine
from ccswap.settings import AutoSwitchSettings
from ccswap.usage_store import UsageEntry, UsageRecovery
from tests.test_agy import auth, native, provider, read_native, two_accounts  # noqa: F401
from tests.test_agy_autoswitch import NOW, UNUSED, FakeAgySwitcher, _account, _usage

FETCHED = NOW - 60


def _entry(usage, **fields):
    return UsageEntry(last_good=usage, fetched_at=FETCHED, age_s=NOW - FETCHED, **fields)


IDLE = _usage(40, 0, five_hour_reset=FETCHED - 1)


@pytest.mark.parametrize(("change", "ok"), [
    ({}, True),
    ({"usage": _usage(40, 0, five_hour_reset=0)}, True),  # 1970 placeholder: never used
    ({"usage": _usage(40, 0, five_hour_reset=NOW + 3_600)}, False),  # running at 0%
    ({"usage": _usage(40, 0, five_hour_reset=FETCHED + 1)}, False),  # reset after the reading
    ({"usage": _usage(100, 0, five_hour_reset=FETCHED - 1)}, False),  # weekly exhausted
    ({"usage": {"scoped": IDLE["scoped"][1:]}}, False),  # no Gemini weekly window
    ({"usage": {"scoped": IDLE["scoped"][:1]}}, False),  # no Gemini 5h window
    ({"usage": None}, False),
    ({"fetched_at": NOW - agy_warmup.MAX_USAGE_AGE_S - 1}, False),  # stale
    ({"fetched_at": None}, False),
    ({"last_error": "Antigravity usage unavailable"}, False),
    ({"recovery": UsageRecovery("refresh-persistence", "/x")}, False),
    ({"active": True}, False),
    ({"switchable": False}, False),
])
def test_eligibility(change, ok):
    entry = _entry(change.get("usage", IDLE), last_error=change.get("last_error"),
                   recovery=change.get("recovery"))
    if "fetched_at" in change:
        entry = replace(entry, fetched_at=change["fetched_at"])
    account = _account("1", None, active=change.get("active", False),
                       switchable=change.get("switchable", True))
    assert agy_warmup.eligible(replace(account, usage=entry), NOW) is ok


def _idle_cache(provider, number="1"):
    now = time.time()
    usage = _usage(40, 0, five_hour_reset=now - 60, weekly_reset=now + 86_400)
    usage["scoped"][2]["resets_at"] = usage["scoped"][3]["resets_at"] = UNUSED
    cached = {"lastGood": usage, "fetchedAt": now, "attemptedAt": now, "error": None, "recovery": None}
    path = provider.backup_dir / f"usage-{number}.json"
    provider._write(path, cached)
    return path


def _run(provider, events, *, dry_run=False):
    agy_warmup.tick(provider, time.time, events.append, lambda: True, dry_run=dry_run)


def test_warmup_runs_in_private_home_and_writes_back_rotation(provider, monkeypatch):
    two_accounts(provider)  # account 2 is the active login
    cache = _idle_cache(provider)
    _idle_cache(provider, "2")
    before = cache.read_text()
    rotated = auth()
    rotated["token"]["refresh_token"] = "synthetic-rotated"
    guard = provider.backup_dir / agy_warmup.STATE_FILENAME
    calls = []

    def run(argv, **kwargs):
        env = kwargs["env"]
        calls.append(argv)
        assert argv[1:] == ["-p", "Reply OK.", "--output-format", "json",
                            "--sandbox", "--disable-slash-commands"]
        assert env["HOME"] != str(Path.home()) and env["HOME"] == str(kwargs["cwd"])
        assert env["USERPROFILE"] == env["HOME"]
        assert env["SSH_TTY"] == "/dev/ccswap-usage"
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert 0 < kwargs["timeout"] <= 45
        # The guard is durable before the child can spend quota.
        assert agy_warmup._key("one@example.com") in json.loads(guard.read_text())
        provider._write(Path(env["HOME"]) / agy._RELATIVE_AUTH, rotated)
        return SimpleNamespace(returncode=0, stdout='{"response": "OK"}', stderr="")

    monkeypatch.setattr(agy.spawn, "run", run)
    events = []
    _run(provider, events)
    assert len(calls) == 1
    assert events == ["Account-1: warmup request completed"]
    assert json.loads(provider._credential_path("1").read_text()) == rotated
    assert read_native()["id_token_email"] == "two@example.com"
    assert cache.read_text() == before
    expiry = json.loads(guard.read_text())[agy_warmup._key("one@example.com")]
    assert time.time() + 5 * 3600 < expiry <= time.time() + 5 * 3600 + 45

    _run(provider, events)  # guarded: no second prompt
    assert len(calls) == 1


def test_active_account_is_never_warmed(provider, monkeypatch):
    native(auth())
    provider.add_account()
    _idle_cache(provider)
    monkeypatch.setattr(agy.spawn, "run", lambda *a, **k: pytest.fail("spawned"))
    events = []
    _run(provider, events)
    assert events == []


@pytest.mark.parametrize("content", ["not json", '{"key": "soon"}', "[]"])
def test_corrupt_guard_blocks(provider, monkeypatch, content):
    two_accounts(provider)
    _idle_cache(provider)
    (provider.backup_dir / agy_warmup.STATE_FILENAME).write_text(content)
    monkeypatch.setattr(agy.spawn, "run", lambda *a, **k: pytest.fail("spawned"))
    events = []
    _run(provider, events)
    assert events == ["Account-1: warmup skipped or failed"]
    with pytest.raises(ValueError):
        _run(provider, events, dry_run=True)


def test_dry_run_spawns_nothing(provider, monkeypatch):
    two_accounts(provider)
    _idle_cache(provider)
    monkeypatch.setattr(agy.spawn, "run", lambda *a, **k: pytest.fail("spawned"))
    events = []
    _run(provider, events, dry_run=True)
    assert events == ["Account-1: would warm five-hour window"]
    assert not (provider.backup_dir / agy_warmup.STATE_FILENAME).exists()


def test_refresh_conflict_during_warmup_follows_recovery_flow(provider, monkeypatch):
    two_accounts(provider)
    cache = _idle_cache(provider)
    external = auth(future_field="external-write")
    refreshed = auth(future_field="refreshed")

    def run(argv, **kwargs):
        provider._write(provider._credential_path("1"), external)
        provider._write(Path(kwargs["env"]["HOME"]) / agy._RELATIVE_AUTH, refreshed)
        return SimpleNamespace(returncode=0, stdout="{}", stderr="")

    monkeypatch.setattr(agy.spawn, "run", run)
    events = []
    _run(provider, events)
    assert events == ["Account-1: warmup skipped or failed"]
    assert json.loads(provider._credential_path("1").read_text()) == external
    assert json.loads(cache.read_text())["recovery"]["kind"] == "refresh-conflict"
    assert agy_warmup._key("one@example.com") in json.loads(
        (provider.backup_dir / agy_warmup.STATE_FILENAME).read_text())


def test_only_the_agy_engine_runs_warmup_and_only_when_enabled(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(agy_warmup, "tick", lambda *a, **k: calls.append(k["dry_run"]))
    switcher = FakeAgySwitcher(tmp_path, (_account("1", _usage(1, 1), active=True),))
    on = AutoSwitchSettings(antigravity_warmup=True)
    CodexAutoSwitchEngine(switcher, on, lambda event: None, clock=lambda: NOW).tick()
    assert calls == []
    AgyAutoSwitchEngine(switcher, AutoSwitchSettings(), lambda event: None, clock=lambda: NOW).tick()
    assert calls == []
    events = []
    AgyAutoSwitchEngine(switcher, on, events.append, clock=lambda: NOW, dry_run=True).tick()
    assert calls == [True]


def test_warmup_crash_never_breaks_switching(tmp_path, monkeypatch):
    def boom(*args, **kwargs):
        raise ValueError("Invalid warmup guard state")

    monkeypatch.setattr(agy_warmup, "tick", boom)
    switcher = FakeAgySwitcher(tmp_path, (_account("1", _usage(1, 1), active=True),))
    events = []
    engine = AgyAutoSwitchEngine(switcher, AutoSwitchSettings(antigravity_warmup=True),
                                 events.append, clock=lambda: NOW)
    engine.tick()
    assert events[-1].kind == "warmup"
    assert events[-1].message == "Warmup unavailable; switching continues"
