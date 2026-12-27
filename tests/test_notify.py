"""Tests for notify.command dispatch (notify.py) and its settings section."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from ccswap import notify
from ccswap.autoswitch import (
    AllExhaustedEvent,
    QuarantineEvent,
    ErrorEvent,
    PollEvent,
    SwitchEvent,
)
from ccswap.notify import EventNotifier, parse_event_kinds
from ccswap.settings import (
    NOTIFY_DEFAULT_EVENTS,
    NotifySettings,
    load_notify_settings,
    set_setting,
    settings_path,
)


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict, dict[str, str]]] = []

    def __call__(self, command: str, payload: str, env: dict[str, str]) -> int:
        self.calls.append((command, json.loads(payload), env))
        return 0


def _switch(**kw) -> SwitchEvent:
    return SwitchEvent(
        trigger="proactive",
        from_ref={"number": 1, "email": "a@example.com"},
        to_ref={"number": 2, "email": "b@example.com"},
        **kw,
    )


def _notifier(events: str = NOTIFY_DEFAULT_EVENTS, clock=None):
    rec = Recorder()
    n = EventNotifier(
        NotifySettings(command="notify-me", events=events),
        "claude",
        clock=clock or FakeClock(),
        runner=rec,
        background=False,
    )
    return n, rec


class TestSettings:
    def test_defaults_when_absent(self, tmp_path: Path):
        assert load_notify_settings(tmp_path) == NotifySettings()
        assert NotifySettings().command is None

    def test_reads_section(self, tmp_path: Path):
        settings_path(tmp_path).write_text(
            json.dumps({"notify": {"command": " say hi ", "events": "switch"}})
        )
        assert load_notify_settings(tmp_path) == NotifySettings(
            command="say hi", events="switch"
        )

    def test_bad_types_fall_back(self, tmp_path: Path):
        settings_path(tmp_path).write_text(
            json.dumps({"notify": {"command": 5, "events": ""}})
        )
        assert load_notify_settings(tmp_path) == NotifySettings()

    def test_config_set(self, tmp_path: Path):
        set_setting(tmp_path, "notify.command", "echo hi")
        assert load_notify_settings(tmp_path).command == "echo hi"

    def test_no_command_no_notifier(self, tmp_path: Path):
        assert EventNotifier.for_engine(tmp_path, "claude", False) is None
        set_setting(tmp_path, "notify.command", "true")
        assert EventNotifier.for_engine(tmp_path, "claude", False) is not None


class TestSelection:
    def test_parse_kinds(self):
        assert parse_event_kinds(" Switch , error,,") == {"switch", "error"}
        assert parse_event_kinds(None) == frozenset()

    def test_switch_sent_with_payload_and_env(self):
        n, rec = _notifier()
        n.handle(_switch())
        [(command, payload, env)] = rec.calls
        assert command == "notify-me"
        assert payload["event"] == "switch"
        assert payload["to"]["number"] == 2
        assert env["CCSWAP_EVENT"] == "switch"
        assert env["CCSWAP_TITLE"] == "Claude Code: Auto-switched account"
        assert env["CCSWAP_PROVIDER"] == "claude" and payload["provider"] == "claude"
        assert env["CCSWAP_MESSAGE"].startswith("Switched Account-1 -> Account-2")

    def test_unselected_kind_not_sent(self):
        n, rec = _notifier()
        n.handle(PollEvent(active=None, headroom={}, threshold=90.0))
        assert rec.calls == []

    def test_dry_run_switch_not_sent(self):
        n, rec = _notifier()
        n.handle(_switch(dry_run=True))
        assert rec.calls == []

    def test_events_setting_narrows(self):
        n, rec = _notifier(events="switch")
        n.handle(ErrorEvent(message="boom"))
        n.handle(_switch())
        assert [c[1]["event"] for c in rec.calls] == ["switch"]


class TestRepeats:
    def test_switch_never_held_back(self):
        n, rec = _notifier()
        n.handle(_switch())
        n.handle(_switch())
        assert len(rec.calls) == 2

    def test_recurring_event_held_back_until_window_passes(self):
        clock = FakeClock()
        n, rec = _notifier(clock=clock)
        n.handle(AllExhaustedEvent(earliest_reset_at="2026-11-11T10:00:00Z"))
        # A changed reset time is still the same condition.
        n.handle(AllExhaustedEvent(earliest_reset_at="2026-11-11T11:30:00Z"))
        assert len(rec.calls) == 1
        clock.now += notify.REPEAT_S
        n.handle(AllExhaustedEvent(earliest_reset_at="2026-11-11T12:00:00Z"))
        assert len(rec.calls) == 2

    def test_each_account_quarantine_is_sent(self):
        n, rec = _notifier()
        n.handle(QuarantineEvent(number="1", email="user1@example.com", reason="dead"))
        n.handle(QuarantineEvent(number="2", email="user2@example.com", reason="dead"))
        assert len(rec.calls) == 2

    def test_distinct_errors_each_sent(self):
        n, rec = _notifier()
        n.handle(ErrorEvent(message="timeout"))
        n.handle(ErrorEvent(message="http-500"))
        n.handle(ErrorEvent(message="timeout"))
        assert len(rec.calls) == 2


class TestFailures:
    def test_runner_exception_is_swallowed(self, caplog):
        def boom(*_):
            raise OSError("no shell")

        n = EventNotifier(
            NotifySettings(command="x"), "claude", runner=boom, background=False
        )
        n.handle(_switch())  # must not raise
        assert "notify.command failed" in caplog.text

    def test_settings_error_disables_notifier(self, tmp_path: Path, monkeypatch):
        def boom(_):
            raise RuntimeError("bad settings")

        monkeypatch.setattr(notify, "load_notify_settings", boom)
        assert EventNotifier.for_engine(tmp_path, "claude", False) is None

    def test_slow_command_does_not_block_the_caller(self):
        import threading

        release = threading.Event()
        n = EventNotifier(
            NotifySettings(command="x"), "claude",
            runner=lambda *_: release.wait(5) and 0,
        )
        n.handle(_switch())  # returns while the runner is still blocked
        workers = [t for t in threading.enumerate() if t.name == "ccswap-notify"]
        assert workers and all(t.is_alive() for t in workers)
        release.set()
        for t in workers:
            t.join(5)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell command")
class TestRealShell:
    def test_command_receives_stdin_and_env(self, tmp_path: Path):
        out = tmp_path / "out.txt"
        n = EventNotifier(
            NotifySettings(
                command=f'cat > "{out}"; printf "%s|%s" "$CCSWAP_EVENT" "$CCSWAP_TITLE" >> "{out}"'
            ),
            "claude",
            background=False,
        )
        n.handle(_switch())
        text = out.read_text()
        payload, tail = text.rsplit("}", 1)
        assert json.loads(payload + "}")["event"] == "switch"
        assert tail == "switch|Claude Code: Auto-switched account"

    def test_hung_command_is_killed_and_logged(self, caplog, monkeypatch):
        monkeypatch.setattr(notify, "COMMAND_TIMEOUT_S", 0.3)
        n = EventNotifier(NotifySettings(command="sleep 5"), "claude", background=False)
        n.handle(_switch())
        assert "timed out" in caplog.text

    def test_timeout_kills_the_commands_children(self, tmp_path: Path, monkeypatch):
        import time

        monkeypatch.setattr(notify, "COMMAND_TIMEOUT_S", 0.3)
        survived = tmp_path / "survived"
        # A child that outlives the timeout writes the file; a killed one can't.
        # This checks behavior, not the pid, so an unreaped zombie can't fool it.
        n = EventNotifier(
            NotifySettings(command=f'(sleep 1; touch "{survived}") & wait'),
            "claude",
            background=False,
        )
        n.handle(_switch())
        time.sleep(1.5)
        assert not survived.exists(), "the command's child outlived the timeout"

    def test_failing_command_is_logged(self, caplog):
        n = EventNotifier(
            NotifySettings(command="echo nope >&2; exit 3"), "claude", background=False
        )
        n.handle(_switch())
        assert "notify.command exited 3: nope" in caplog.text

def test_dry_run_engine_gets_no_notifier(tmp_path: Path):
    set_setting(tmp_path, "notify.command", "true")
    assert EventNotifier.for_engine(tmp_path, "claude", True) is None


def test_title_names_the_provider():
    assert notify.event_title("switch", "codex") == "Codex: Auto-switched account"
    assert notify.event_title("all-exhausted", "agy") == "Antigravity: All accounts exhausted"
    assert notify.event_title("account-exhausted", "opencode-ultra") == "OpenCode: Account exhausted"
    assert notify.event_title("spend-active", "claude") == "Claude Code: Extra usage spend started"
    assert notify.event_title("spend-increase", "claude") == "Claude Code: Extra usage spend increased"


def test_spend_alerts_bypass_hourly_dedup_and_format_unlimited():
    from ccswap.autoswitch import SpendActiveEvent, SpendAlertEvent, SpendIncreaseEvent

    clock = FakeClock()
    n, rec = _notifier(events="spend-active,spend-increase", clock=clock)
    ev1 = SpendActiveEvent(
        account={"number": 1, "email": "a@example.com"},
        used=2.50,
        limit=None,
        currency="USD",
        delta=2.50,
        unlimited=True,
    )
    ev2 = SpendIncreaseEvent(
        account={"number": 1, "email": "a@example.com"},
        used=8.00,
        limit=None,
        currency="USD",
        delta=5.50,
        unlimited=True,
    )
    ev3 = SpendIncreaseEvent(
        account={"number": 1, "email": "a@example.com"},
        used=15.00,
        limit=None,
        currency="USD",
        delta=7.00,
        unlimited=True,
    )
    n.handle(ev1)
    clock.now += 60
    n.handle(ev2)
    clock.now += 60
    n.handle(ev3)
    assert [c[1]["event"] for c in rec.calls] == [
        "spend-active",
        "spend-increase",
        "spend-increase",
    ]
    assert "unlimited" in rec.calls[0][2]["CCSWAP_MESSAGE"]
    assert rec.calls[2][1]["used"] == 15.0
    # The stream contract: every event line carries schemaVersion and ts.
    assert {"schemaVersion", "ts"} <= rec.calls[0][1].keys()


def test_spend_alert_uses_the_account_currency():
    from ccswap.autoswitch import SpendIncreaseEvent

    ev = SpendIncreaseEvent(
        account={"number": 2, "email": ""}, used=12.0, limit=40.0, currency="EUR", delta=6.0,
    )
    assert ev.kind == "spend-increase"
    assert ev.human() == "extra usage increased on Account-2: +EUR 6.00 (total EUR 12.00, EUR 40.00 cap)"


def test_spend_alerts_are_included_in_default_events():
    from ccswap.autoswitch import SpendActiveEvent, SpendAlertEvent, SpendIncreaseEvent

    defaults = parse_event_kinds(NOTIFY_DEFAULT_EVENTS)
    assert "spend-active" in defaults
    assert "spend-increase" in defaults

    n, rec = _notifier()
    n.handle(
        SpendActiveEvent(
            account={"number": 1, "email": "a@example.com"},
            used=1.25,
            limit=50.0,
            currency="USD",
            delta=1.25,
        )
    )
    n.handle(
        SpendIncreaseEvent(
            account={"number": 1, "email": "a@example.com"},
            used=6.50,
            limit=50.0,
            currency="USD",
            delta=5.25,
        )
    )
    assert [c[1]["event"] for c in rec.calls] == ["spend-active", "spend-increase"]


def test_switch_blocked_on_two_accounts_both_sent():
    from ccswap.autoswitch import SwitchBlockedEvent

    def blocked(n: int) -> SwitchBlockedEvent:
        return SwitchBlockedEvent(
            active={"number": n, "email": f"{n}@example.com"},
            used_pct=98.0,
            gate="",
            gate_pct=90.0,
            reason="no-viable-target",
            candidates=["#3 skip-live-session"],
        )

    n, rec = _notifier()
    n.handle(blocked(1))
    n.handle(blocked(2))
    n.handle(blocked(1))
    assert [c[2]["CCSWAP_EVENT"] for c in rec.calls] == ["switch-blocked"] * 2
    assert rec.calls[0][2]["CCSWAP_TITLE"] == "Claude Code: Auto-switch blocked"


def test_codex_credits_spent_repeats_hourly_per_account():
    from ccswap.codex_autoswitch import CodexCreditsSpentEvent

    def spent(n: int, balance: float) -> CodexCreditsSpentEvent:
        return CodexCreditsSpentEvent(
            account={"number": n, "email": f"{n}@example.com"}, previous=100.0, balance=balance,
        )

    n, rec = _notifier()
    n.handle(spent(1, 99.0))
    n.handle(spent(1, 98.0))  # same account inside the hour: held back
    n.handle(spent(2, 90.0))
    assert [c[2]["CCSWAP_EVENT"] for c in rec.calls] == ["codex-credits-spent"] * 2
    assert notify.event_title("codex-credits-spent", "codex") == "Codex: Credits spent"


def test_relogin_required_is_default_and_repeats_hourly_per_account():
    from ccswap.autoswitch import ReloginRequiredEvent

    defaults = parse_event_kinds(NOTIFY_DEFAULT_EVENTS)
    assert "relogin-required" in defaults

    def expired(n: int) -> ReloginRequiredEvent:
        return ReloginRequiredEvent(
            account={"number": n, "email": f"{n}@example.com"},
            reason="re-login needed",
            instruction=f"run 'ccswap relogin {n}'",
        )

    clock = {"now": 0.0}
    n, rec = _notifier(clock=lambda: clock["now"])
    n.handle(expired(1))
    n.handle(expired(2))
    clock["now"] = 59 * 60
    n.handle(expired(1))  # same account inside the hour: held back
    assert [c[2]["CCSWAP_EVENT"] for c in rec.calls] == ["relogin-required"] * 2
    assert rec.calls[0][2]["CCSWAP_TITLE"] == "Claude Code: Login expired"
    clock["now"] = 61 * 60
    n.handle(expired(1))
    assert len(rec.calls) == 3
