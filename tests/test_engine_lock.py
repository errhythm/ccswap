"""One live auto-switch engine per provider (``hold_engine_lock``)."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from ccswap import autoswitch, cli
from ccswap.autoswitch import AutoSwitchEngine, ErrorEvent, hold_engine_lock
from ccswap.codex_autoswitch import CodexAutoSwitchEngine
from ccswap.exceptions import LockError


def test_a_dry_run_takes_no_lock(tmp_path: Path):
    held = hold_engine_lock(tmp_path, "claude", dry_run=False)
    assert hold_engine_lock(tmp_path, "claude", dry_run=True) is None
    held.release()


def test_another_process_holding_it_is_named(tmp_path: Path):
    held = hold_engine_lock(tmp_path, "codex", dry_run=False)
    (tmp_path / ".autoswitch-codex.pid").write_text("4242")  # as if another process
    started = time.monotonic()
    with pytest.raises(LockError, match=r"Another Codex auto-switch .*\(process 4242\)"):
        hold_engine_lock(tmp_path, "codex", dry_run=False)
    assert time.monotonic() - started < 1  # refused at once, no wait
    # Other providers are independent.
    hold_engine_lock(tmp_path, "agy", dry_run=False).release()
    held.release()
    hold_engine_lock(tmp_path, "codex", dry_run=False).release()


def test_a_restart_waits_for_the_engine_this_process_stopped(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(autoswitch, "ENGINE_RESTART_WAIT_S", 5.0)
    old = hold_engine_lock(tmp_path, "claude", dry_run=False)
    threading.Timer(0.2, old.release).start()  # its tick ends
    hold_engine_lock(tmp_path, "claude", dry_run=False).release()


def test_a_restart_gives_up_when_the_old_engine_never_lets_go(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(autoswitch, "ENGINE_RESTART_WAIT_S", 0.2)
    old = hold_engine_lock(tmp_path, "claude", dry_run=False)
    with pytest.raises(LockError, match="already running"):
        hold_engine_lock(tmp_path, "claude", dry_run=False)
    old.release()


def test_both_run_loops_refuse_and_release(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(autoswitch, "ENGINE_RESTART_WAIT_S", 0.1)
    claude = object.__new__(AutoSwitchEngine)
    claude.switcher, claude.dry_run = SimpleNamespace(backup_dir=tmp_path), False
    codex = object.__new__(CodexAutoSwitchEngine)
    codex.switcher, codex.dry_run = SimpleNamespace(backup_dir=tmp_path), False
    for engine, provider in ((claude, "claude"), (codex, "codex")):
        held = hold_engine_lock(tmp_path, provider, dry_run=False)
        with pytest.raises(LockError):
            engine.run_loop()
        held.release()
    # A loop that ends gives the lock back.
    codex._stop, codex._wake = threading.Event(), threading.Event()
    codex._stop.set()
    assert codex.run_loop() == 0
    hold_engine_lock(tmp_path, "codex", dry_run=False).release()


def test_ccswap_auto_reports_a_busy_antigravity_engine_and_carries_on():
    engine = MagicMock()
    engine.claim.side_effect = LockError("Another Antigravity auto-switch is already running.")
    cli._run_side_loop(engine)
    engine.run_loop.assert_not_called()
    (event,), _ = engine.on_event.call_args
    assert isinstance(event, ErrorEvent) and not event.transient
    assert "Antigravity" in event.message


def test_a_refused_ccswap_auto_exits_0_so_launchd_does_not_relaunch_it(capsys):
    engine = MagicMock()
    engine.claim.side_effect = LockError("Another Claude auto-switch is already running.")
    with pytest.raises(SystemExit) as exc:
        cli._claim_or_exit(engine, json_output=False)
    assert exc.value.code == 0
    printed = capsys.readouterr()
    assert "already running" in printed.err + printed.out
