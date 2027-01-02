"""Tests for the CLI module."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import textwrap
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ccswap import __version__
from ccswap import cli
from ccswap.credentials import ActiveCredentials
from ccswap.printer import warning
from ccswap.settings import set_setting
from ccswap.switcher import ClaudeAccountSwitcher
from tests.test_autoswitch import EngineHarness, _entry_for, _usage

# src layout: ensure subprocess can find ccswap
_SRC_DIR = str(Path(__file__).resolve().parent.parent / "src")

# A throwaway HOME for subprocesses. The in-process autouse Keychain/HOME guards
# do NOT reach child processes, so a spawned ``python -m ccswap`` would
# otherwise resolve to the developer's real ``~/.claude-swap-backup`` and run the
# data migration against real accounts (touching the real Keychain on macOS). An empty,
# isolated HOME has no ``sequence.json`` → the migration skips before any Keychain
# access, and no ``.claude.json`` → no account to read.
# Allocated under pytest's basetemp so its own retention reclaims it, rather
# than a sweep at exit that a signal-killed worker never reaches.
_ISOLATED_HOME: str | None = None


@pytest.fixture(autouse=True, scope="session")
def _isolated_subprocess_home(tmp_path_factory):
    global _ISOLATED_HOME
    _ISOLATED_HOME = str(tmp_path_factory.mktemp("subproc-home"))


def _subprocess_env(**extra: str) -> dict[str, str]:
    """Build env dict with PYTHONPATH pointing at src/ and an isolated HOME.

    HOME/USERPROFILE default to a throwaway dir so the spawned CLI never touches
    the developer's real backup dir or Keychain; callers may still override HOME
    explicitly (e.g. ``_subprocess_env(HOME=str(temp_home))``), in which case
    USERPROFILE mirrors it unless the caller set USERPROFILE too.
    """
    env = {**os.environ, **extra}
    env["PYTHONPATH"] = _SRC_DIR + os.pathsep + env.get("PYTHONPATH", "")
    if "HOME" not in extra:
        # Falling through here would point the child at the real HOME.
        assert _ISOLATED_HOME is not None, "_isolated_subprocess_home did not run"
        env["HOME"] = _ISOLATED_HOME
        env["USERPROFILE"] = _ISOLATED_HOME
    elif "USERPROFILE" not in extra:
        env["USERPROFILE"] = extra["HOME"]
    # CLAUDE_CONFIG_DIR / XDG_DATA_HOME bypass HOME in path resolution, so a
    # developer with either exported would otherwise point the spawned CLI back
    # at real config/backup paths (and on macOS, the real Keychain). Drop them
    # unless a caller set them deliberately.
    for var in ("CLAUDE_CONFIG_DIR", "XDG_DATA_HOME"):
        if var not in extra:
            env.pop(var, None)
    # A child is outside conftest.py's in-process socket guard, and `cli.main`
    # reaches `check_for_update` -> `urlopen(PYPI_URL)` on most invocations.
    # Route it through a dead loopback proxy that no_proxy can't bypass.
    for var in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
        if var not in extra:
            env[var] = "http://127.0.0.1:1"
    for var in ("no_proxy", "NO_PROXY"):
        if var not in extra:
            env[var] = ""
    return env


class TestCLI:
    """Test CLI argument parsing and execution."""

    def test_version_flag(self):
        """Test --version flag."""
        result = subprocess.run(
            [sys.executable, "-m", "ccswap", "--version"],
            capture_output=True,
            text=True,
            env=_subprocess_env(),
        )
        assert result.returncode == 0
        assert __version__ in result.stdout

    def test_help_flag(self):
        """Test --help flag."""
        result = subprocess.run(
            [sys.executable, "-m", "ccswap", "--help"],
            capture_output=True,
            text=True,
            env=_subprocess_env(),
        )
        assert result.returncode == 0
        assert "Multi-Account Switcher" in result.stdout
        # Bare subcommands are the documented interface and lead the help.
        assert "cswap add" in result.stdout or "add " in result.stdout
        assert "switch <num|email>" in result.stdout
        assert "list " in result.stdout
        assert "status " in result.stdout
        # The legacy `--flag` spellings still work but are hidden from the
        # options section; only the "keep working" note may mention them.
        options_section = result.stdout.split("Flags combine with subcommands:")[0]
        assert "--add-account" not in options_section
        assert "--switch " not in options_section
        assert "--list" not in options_section
        assert "--status" not in options_section
        # ...and the note that they keep working is still present.
        assert "keep working" in result.stdout

    def test_no_args_shows_error(self):
        """Test that running without args (non-TTY) shows a clean no-command error."""
        result = subprocess.run(
            [sys.executable, "-m", "ccswap"],
            capture_output=True,
            text=True,
            env=_subprocess_env(),
        )
        assert result.returncode == 2
        assert "no command given" in result.stderr
        # The now-hidden legacy flags must not leak into the error.
        assert "--add-account" not in result.stderr
        assert "one of the arguments" not in result.stderr

    def test_mutually_exclusive_args(self):
        """Test that mutually exclusive args are enforced."""
        result = subprocess.run(
            [sys.executable, "-m", "ccswap", "--list", "--status"],
            capture_output=True,
            text=True,
            env=_subprocess_env(),
        )
        assert result.returncode != 0
        assert "not allowed" in result.stderr.lower()

    def test_debug_flag_accepted(self):
        """Test that --debug flag is accepted."""
        result = subprocess.run(
            [sys.executable, "-m", "ccswap", "--debug", "--status"],
            capture_output=True,
            text=True,
            env=_subprocess_env(),
        )
        # Should run (may fail due to no config, but flag should be accepted)
        assert "--debug" not in result.stderr or "unrecognized" not in result.stderr

    def test_token_status_flag_requires_list(self, capsys):
        """--token-status should only be accepted alongside --list."""
        with patch.object(sys, "argv", ["claude-swap", "--token-status", "--status"]):
            with pytest.raises(SystemExit) as excinfo:
                cli.main()

        assert excinfo.value.code == 2
        assert "--token-status can only be used with 'list'" in capsys.readouterr().err

    def test_token_status_flag_is_forwarded_to_list(self):
        """--list --token-status should call list_accounts(show_token_status=True)."""
        with patch("ccswap.cli.ClaudeAccountSwitcher") as switcher_cls, \
             patch.object(sys, "argv", ["claude-swap", "--list", "--token-status"]), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch("ccswap.update_check.check_for_update", return_value=None):
            cli.main()

        switcher_cls.return_value.list_accounts.assert_called_once_with(
            show_token_status=True,
            json_output=False,
            sort=None,
        )

    def test_strategy_best_requires_switch(self, capsys):
        """--strategy should only be accepted alongside --switch."""
        with patch.object(sys, "argv", ["claude-swap", "--strategy", "best", "--list"]):
            with pytest.raises(SystemExit) as excinfo:
                cli.main()

        assert excinfo.value.code == 2
        assert "--strategy can only be used with bare 'switch'" in capsys.readouterr().err

    def test_strategy_next_available_requires_switch(self, capsys):
        """--strategy next-available should only be accepted alongside --switch."""
        with patch.object(sys, "argv", ["claude-swap", "--strategy", "next-available", "--list"]):
            with pytest.raises(SystemExit) as excinfo:
                cli.main()

        assert excinfo.value.code == 2
        assert "--strategy can only be used with bare 'switch'" in capsys.readouterr().err

    def test_strategy_rejects_unknown_value(self, capsys):
        """argparse rejects strategies outside the known choices."""
        with patch.object(sys, "argv", ["claude-swap", "--switch", "--strategy", "bogus"]):
            with pytest.raises(SystemExit) as excinfo:
                cli.main()

        assert excinfo.value.code == 2

    def test_switch_strategy_forwarded(self):
        """--switch --strategy best forwards the strategy to switch()."""
        from ccswap.settings import AutoSwitchSettings

        with patch("ccswap.cli.ClaudeAccountSwitcher") as switcher_cls, \
             patch.object(sys, "argv", ["claude-swap", "--switch", "--strategy", "best"]), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch("ccswap.settings.load_settings",
                   return_value=AutoSwitchSettings()), \
             patch("ccswap.update_check.check_for_update", return_value=None):
            cli.main()

        switcher_cls.return_value.switch.assert_called_once_with(
            strategy="best", json_output=False, models=(), model_source=None
        )

    def test_switch_strategy_falls_back_to_configured_model(self):
        """Without --model, the persistent autoswitch.model steers the
        strategy — reported as coming from the setting, not the CLI."""
        from ccswap.settings import AutoSwitchSettings

        with patch("ccswap.cli.ClaudeAccountSwitcher") as switcher_cls, \
             patch.object(sys, "argv", ["claude-swap", "--switch", "--strategy", "best"]), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch("ccswap.settings.load_settings",
                   return_value=AutoSwitchSettings(model="Fable")), \
             patch("ccswap.update_check.check_for_update", return_value=None):
            cli.main()

        switcher_cls.return_value.switch.assert_called_once_with(
            strategy="best", json_output=False,
            models=("Fable",), model_source="autoswitch.model",
        )

    def test_switch_model_flag_overrides_setting(self):
        """--model beats autoswitch.model, is deduped, and reports 'cli'."""
        from ccswap.settings import AutoSwitchSettings

        with patch("ccswap.cli.ClaudeAccountSwitcher") as switcher_cls, \
             patch.object(sys, "argv", [
                 "claude-swap", "--switch", "--strategy", "next-available",
                 "--model", "Opus, opus,Fable",
             ]), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch("ccswap.settings.load_settings",
                   return_value=AutoSwitchSettings(model="Sonnet")), \
             patch("ccswap.update_check.check_for_update", return_value=None):
            cli.main()

        switcher_cls.return_value.switch.assert_called_once_with(
            strategy="next-available", json_output=False,
            models=("Opus", "Fable"), model_source="cli",
        )

    def test_switch_model_without_strategy_is_rejected(self, capsys):
        """--model is meaningless without a usage-aware strategy."""
        with patch.object(sys, "argv", ["claude-swap", "--switch", "--model", "Fable"]):
            with pytest.raises(SystemExit) as excinfo:
                cli.main()
        assert excinfo.value.code == 2
        assert "--model can only be used with" in capsys.readouterr().err

    def test_plain_switch_passes_no_strategy(self):
        """Bare --switch forwards strategy=None."""
        with patch("ccswap.cli.ClaudeAccountSwitcher") as switcher_cls, \
             patch.object(sys, "argv", ["claude-swap", "--switch"]), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch("ccswap.update_check.check_for_update", return_value=None):
            cli.main()

        switcher_cls.return_value.switch.assert_called_once_with(
            strategy=None, json_output=False, models=(), model_source=None
        )

    def test_slot_flag_requires_add_account(self, capsys):
        """--slot should only be accepted alongside --add-account or --add-token."""
        with patch.object(sys, "argv", ["claude-swap", "--list", "--slot", "3"]):
            with pytest.raises(SystemExit) as excinfo:
                cli.main()

        assert excinfo.value.code == 2
        assert "--slot can only be used with 'add' or 'add-token'" in capsys.readouterr().err

    def test_slot_flag_in_help(self):
        """--slot should appear in help output."""
        result = subprocess.run(
            [sys.executable, "-m", "ccswap", "--help"],
            capture_output=True,
            text=True,
            env=_subprocess_env(),
        )
        assert "--slot" in result.stdout

    def test_account_flag_requires_export(self, capsys):
        """--account should only be accepted alongside --export."""
        with patch.object(
            sys, "argv", ["claude-swap", "--list", "--account", "1"]
        ):
            with pytest.raises(SystemExit) as excinfo:
                cli.main()
        assert excinfo.value.code == 2
        assert "--account can only be used with 'export'" in capsys.readouterr().err

    def test_force_flag_requires_import_or_switch_to(self, capsys):
        """--force should only be accepted alongside --import or --switch-to."""
        with patch.object(sys, "argv", ["claude-swap", "--list", "--force"]):
            with pytest.raises(SystemExit) as excinfo:
                cli.main()
        assert excinfo.value.code == 2
        assert (
            "--force can only be used with 'import' or 'switch <num|email>'"
            in capsys.readouterr().err
        )

    def test_switch_to_force_forwarded(self):
        """--switch-to 2 --force forwards force=True to switch_to()."""
        with patch("ccswap.cli.ClaudeAccountSwitcher") as switcher_cls, \
             patch.object(sys, "argv", ["claude-swap", "--switch-to", "2", "--force"]), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch("ccswap.update_check.check_for_update", return_value=None):
            cli.main()

        switcher_cls.return_value.switch_to.assert_called_once_with(
            "2", json_output=False, force=True
        )

    def test_switch_to_without_force_forwards_false(self):
        """Plain --switch-to forwards force=False."""
        with patch("ccswap.cli.ClaudeAccountSwitcher") as switcher_cls, \
             patch.object(sys, "argv", ["claude-swap", "--switch-to", "2"]), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch("ccswap.update_check.check_for_update", return_value=None):
            cli.main()

        switcher_cls.return_value.switch_to.assert_called_once_with(
            "2", json_output=False, force=False
        )

    def test_export_and_import_are_mutually_exclusive(self):
        """--export and --import cannot be combined."""
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "ccswap",
                "--export",
                "/tmp/x",
                "--import",
                "/tmp/x",
            ],
            capture_output=True,
            text=True,
            env=_subprocess_env(),
        )
        assert result.returncode != 0
        assert "not allowed" in result.stderr.lower()

    def test_export_in_help(self):
        """The export/import subcommands should appear in help output."""
        result = subprocess.run(
            [sys.executable, "-m", "ccswap", "--help"],
            capture_output=True,
            text=True,
            env=_subprocess_env(),
        )
        assert "export <path>" in result.stdout
        assert "import <path>" in result.stdout

    def test_export_dispatch_calls_transfer(self):
        """--export dispatches into transfer.export_accounts."""
        with patch("ccswap.cli.ClaudeAccountSwitcher") as switcher_cls, \
             patch("ccswap.transfer.export_accounts") as export_fn, \
             patch.object(
                 sys, "argv", ["claude-swap", "--export", "/tmp/x", "--account", "2"]
             ), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch("ccswap.update_check.check_for_update", return_value=None):
            cli.main()
        export_fn.assert_called_once_with(
            switcher_cls.return_value, "/tmp/x", account="2", full=False
        )

    def test_full_flag_requires_export(self, capsys):
        """--full should only be accepted alongside --export."""
        with patch.object(sys, "argv", ["claude-swap", "--list", "--full"]):
            with pytest.raises(SystemExit) as exc_info:
                cli.main()
        assert exc_info.value.code == 2
        assert "--full can only be used with 'export'" in capsys.readouterr().err

    def test_full_flag_dispatches_with_full_true(self):
        """--export --full should pass full=True into export_accounts."""
        with patch("ccswap.cli.ClaudeAccountSwitcher") as switcher_cls, \
             patch("ccswap.transfer.export_accounts") as export_fn, \
             patch.object(
                 sys, "argv", ["claude-swap", "--export", "/tmp/x", "--full"]
             ), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch("ccswap.update_check.check_for_update", return_value=None):
            cli.main()
        export_fn.assert_called_once_with(
            switcher_cls.return_value, "/tmp/x", account=None, full=True
        )

    def test_import_dispatch_calls_transfer(self):
        """--import dispatches into transfer.import_accounts."""
        with patch("ccswap.cli.ClaudeAccountSwitcher") as switcher_cls, \
             patch("ccswap.transfer.import_accounts") as import_fn, \
             patch.object(
                 sys, "argv", ["claude-swap", "--import", "/tmp/x", "--force"]
             ), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch("ccswap.update_check.check_for_update", return_value=None):
            cli.main()
        import_fn.assert_called_once_with(
            switcher_cls.return_value, "/tmp/x", force=True
        )

    def test_upgrade_in_help(self):
        """The upgrade subcommand should appear in help output."""
        result = subprocess.run(
            [sys.executable, "-m", "ccswap", "--help"],
            capture_output=True,
            text=True,
            env=_subprocess_env(),
        )
        assert "upgrade " in result.stdout

    def test_upgrade_dispatches_without_constructing_switcher(self):
        """--upgrade should call run_self_upgrade and skip switcher init."""
        with patch("ccswap.cli.ClaudeAccountSwitcher") as switcher_cls, \
             patch(
                 "ccswap.update_check.run_self_upgrade", return_value=0
             ) as upgrade_fn, \
             patch.object(sys, "argv", ["claude-swap", "--upgrade"]):
            with pytest.raises(SystemExit) as excinfo:
                cli.main()

        assert excinfo.value.code == 0
        upgrade_fn.assert_called_once_with()
        switcher_cls.assert_not_called()

    def test_menubar_flag_dispatches(self, monkeypatch):
        called = {}

        class _FakeSwitcher:
            def __init__(self, *a, **k):
                pass
            def _is_running_in_container(self):
                return False

        def _fake_run(switcher, classic=False):
            called["ran"] = True
            return 0

        monkeypatch.setattr(cli, "ClaudeAccountSwitcher", _FakeSwitcher)
        monkeypatch.setattr(sys, "argv", ["cswap", "--menubar"])
        monkeypatch.setattr(sys, "platform", "darwin")
        monkeypatch.setattr("ccswap.menubar.run", _fake_run, raising=False)
        # geteuid only exists on POSIX; ensure non-root path
        monkeypatch.setattr(cli.os, "geteuid", lambda: 1000, raising=False)

        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 0
        assert called.get("ran") is True

    def test_menubar_classic_flag_reaches_run(self, monkeypatch):
        called = {}

        class _FakeSwitcher:
            def __init__(self, *a, **k):
                pass
            def _is_running_in_container(self):
                return False

        def _fake_run(switcher, classic=False):
            called["classic"] = classic
            return 0

        monkeypatch.setattr(cli, "ClaudeAccountSwitcher", _FakeSwitcher)
        monkeypatch.setattr(sys, "argv", ["cswap", "menubar", "--classic"])
        monkeypatch.setattr(sys, "platform", "darwin")
        monkeypatch.setattr("ccswap.menubar.run", _fake_run, raising=False)
        monkeypatch.setattr(cli.os, "geteuid", lambda: 1000, raising=False)
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 0 and called == {"classic": True}

    def test_classic_flag_needs_menubar(self, monkeypatch, capsys):
        monkeypatch.setattr(sys, "argv", ["cswap", "list", "--classic"])
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 2
        assert "--classic" in capsys.readouterr().err

    def test_menubar_subcommand_dispatches(self, monkeypatch):
        """Bare `cswap menubar` should route exactly like `cswap --menubar`."""
        called = {}

        class _FakeSwitcher:
            def __init__(self, *a, **k):
                pass
            def _is_running_in_container(self):
                return False

        def _fake_run(switcher, classic=False):
            called["ran"] = True
            return 0

        monkeypatch.setattr(cli, "ClaudeAccountSwitcher", _FakeSwitcher)
        monkeypatch.setattr(sys, "argv", ["cswap", "menubar"])
        monkeypatch.setattr(sys, "platform", "darwin")
        monkeypatch.setattr("ccswap.menubar.run", _fake_run, raising=False)
        monkeypatch.setattr(cli.os, "geteuid", lambda: 1000, raising=False)

        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 0
        assert called.get("ran") is True

    def _service_harness(self, monkeypatch, argv):
        """Drive `cswap menubar <service flag>` with launch_agent stubbed out."""
        seen = {"menubar_ran": False}

        class _FakeSwitcher:
            def __init__(self, *a, **k):
                pass

            def _is_running_in_container(self):
                return False

        def _fake_menubar(switcher, classic=False):
            seen["menubar_ran"] = True
            return 0

        def _record(name, payload):
            def _call(*a, **k):
                seen["called"] = name
                return payload

            return _call

        monkeypatch.setattr(cli, "ClaudeAccountSwitcher", _FakeSwitcher)
        monkeypatch.setattr(sys, "argv", argv)
        monkeypatch.setattr(sys, "platform", "darwin")
        monkeypatch.setattr("ccswap.menubar.run", _fake_menubar, raising=False)
        monkeypatch.setattr(cli.os, "geteuid", lambda: 1000, raising=False)
        monkeypatch.setattr(
            "ccswap.launch_agent.install",
            _record(
                "install",
                {
                    "label": "com.ccswap.menubar",
                    "plist": "/tmp/p.plist",
                    "program": ["/tmp/cswap", "menubar"],
                    "stdout_log": "/tmp/o.log",
                    "stderr_log": "/tmp/e.log",
                },
            ),
        )
        monkeypatch.setattr(
            "ccswap.launch_agent.uninstall",
            _record("uninstall", {"label": "com.ccswap.menubar", "was_loaded": True, "removed_plist": True}),
        )
        monkeypatch.setattr(
            "ccswap.launch_agent.status",
            _record(
                "status",
                {
                    "label": "com.ccswap.menubar",
                    "installed": True,
                    "loaded": True,
                    "state": "running",
                    "pid": 4242,
                    "plist": "/tmp/p.plist",
                },
            ),
        )
        return seen

    def test_menubar_install_service_routes_to_launch_agent(self, monkeypatch, capsys):
        seen = self._service_harness(monkeypatch, ["cswap", "menubar", "--install-service"])

        with pytest.raises(SystemExit) as exc:
            cli.main()

        assert exc.value.code == 0
        assert seen["called"] == "install"
        # The service flags must not also start a foreground menu bar.
        assert seen["menubar_ran"] is False
        assert "installed" in capsys.readouterr().out

    def test_install_service_warns_when_the_interpreter_draws_nothing(
        self, monkeypatch, capsys
    ):
        # Installing a login service for a menu bar that cannot draw is the
        # worst case: it survives reboots and shows nothing. See issue #310.
        self._service_harness(monkeypatch, ["cswap", "menubar", "--install-service"])
        monkeypatch.setattr(
            "ccswap.menubar.framework_build_warning", lambda *a: "3.14 draws nothing"
        )

        with pytest.raises(SystemExit):
            cli.main()

        captured = capsys.readouterr()
        assert "3.14 draws nothing" in (captured.out + captured.err)

    def test_install_service_stays_quiet_on_a_supported_interpreter(
        self, monkeypatch, capsys
    ):
        self._service_harness(monkeypatch, ["cswap", "menubar", "--install-service"])
        monkeypatch.setattr(
            "ccswap.menubar.framework_build_warning", lambda *a: None
        )

        with pytest.raises(SystemExit):
            cli.main()

        captured = capsys.readouterr()
        assert "draws nothing" not in (captured.out + captured.err)

    def test_menubar_uninstall_service_routes_to_launch_agent(self, monkeypatch, capsys):
        seen = self._service_harness(monkeypatch, ["cswap", "menubar", "--uninstall-service"])

        with pytest.raises(SystemExit) as exc:
            cli.main()

        assert exc.value.code == 0
        assert seen["called"] == "uninstall"
        assert seen["menubar_ran"] is False
        assert "removed" in capsys.readouterr().out

    def test_menubar_service_status_reports_state_and_pid(self, monkeypatch, capsys):
        seen = self._service_harness(monkeypatch, ["cswap", "menubar", "--service-status"])

        with pytest.raises(SystemExit) as exc:
            cli.main()

        assert exc.value.code == 0
        assert seen["called"] == "status"
        out = capsys.readouterr().out
        assert "running" in out and "4242" in out

    def test_menubar_service_flags_still_refuse_off_macos(self, monkeypatch):
        self._service_harness(monkeypatch, ["cswap", "menubar", "--install-service"])
        monkeypatch.setattr(sys, "platform", "linux")

        with pytest.raises(SystemExit) as exc:
            cli.main()

        assert exc.value.code == 1

    def test_service_flags_are_rejected_outside_menubar(self, monkeypatch, capsys):
        # `--full` already guards this way; without a matching check
        # `cswap list --install-service` would be accepted and silently ignored.
        monkeypatch.setattr(sys, "argv", ["cswap", "list", "--install-service"])

        with pytest.raises(SystemExit) as exc:
            cli.main()

        assert exc.value.code == 2
        assert "can only be used with 'menubar'" in capsys.readouterr().err

    def test_plain_menubar_does_not_touch_the_service(self, monkeypatch):
        seen = self._service_harness(monkeypatch, ["cswap", "menubar"])

        with pytest.raises(SystemExit) as exc:
            cli.main()

        assert exc.value.code == 0
        assert seen["menubar_ran"] is True
        assert "called" not in seen


class TestStarPromptSetting:
    @pytest.mark.parametrize("enabled", [None, True, False])
    def test_switch_honours_setting(self, tmp_path: Path, enabled):
        from ccswap.settings import set_setting

        if enabled is not None:
            set_setting(tmp_path, "ui.starPrompt", "on" if enabled else "off")
        with patch("ccswap.cli.ClaudeAccountSwitcher") as factory, \
             patch("ccswap.paths.get_backup_root", return_value=tmp_path), \
             patch.object(sys, "argv", ["claude-swap", "--switch"]), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch("ccswap.update_check.check_for_update", return_value=None), \
             patch("ccswap.star_prompt.maybe_ask") as ask:
            switcher = factory.return_value
            switcher._get_sequence_data.return_value = {"activeAccountNumber": 1}
            cli.main()
        switcher.switch.assert_called_once()
        if enabled is False:
            ask.assert_not_called()
        else:
            ask.assert_called_once_with(switcher, "1")


class TestUpdateCheckSetting:
    """The passive update hint honours `updates.check` in settings.json."""

    def _run_list(self, backup_root: Path) -> MagicMock:
        check = MagicMock(return_value=None)
        with patch("ccswap.cli.ClaudeAccountSwitcher"), \
             patch("ccswap.paths.get_backup_root", return_value=backup_root), \
             patch.object(sys, "argv", ["claude-swap", "--list"]), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch("ccswap.update_check.check_for_update", check):
            cli.main()
        return check

    def test_checks_by_default(self, tmp_path: Path):
        self._run_list(tmp_path).assert_called_once_with(__version__)

    def test_setting_false_skips_the_check(self, tmp_path: Path):
        from ccswap.settings import set_setting

        set_setting(tmp_path, "updates.check", "false")
        self._run_list(tmp_path).assert_not_called()


class TestCLICommands:
    """Test individual CLI commands."""

    def test_status_no_account(self, temp_home: Path):
        """Test status command with no account."""
        result = subprocess.run(
            [sys.executable, "-m", "ccswap", "--status"],
            capture_output=True,
            text=True,
            env=_subprocess_env(HOME=str(temp_home)),
        )
        # Should succeed even with no account
        assert "No active Claude account" in result.stdout or result.returncode == 0

    def test_list_no_accounts(self, temp_home: Path):
        """Test list command with no accounts."""
        result = subprocess.run(
            [sys.executable, "-m", "ccswap", "--list"],
            capture_output=True,
            text=True,
            input="n\n",  # Answer 'n' to first-run prompt
            env=_subprocess_env(HOME=str(temp_home)),
        )
        assert "No accounts" in result.stdout or "managed" in result.stdout.lower()

    def test_add_token_without_email_dispatches_with_none(self, temp_home: Path, capsys):
        """--add-token without --email should dispatch with email=None (defaulted by switcher)."""
        from ccswap.switcher import ClaudeAccountSwitcher

        with patch.object(
            sys, "argv", ["claude-swap", "--add-token", "sk-ant-oat01-abc"],
        ), patch.object(
            ClaudeAccountSwitcher, "add_account_from_token"
        ) as mock_add, patch(
            "ccswap.update_check.check_for_update", return_value=None
        ):
            cli.main()

        mock_add.assert_called_once_with(
            token="sk-ant-oat01-abc", email=None, slot=None
        )

    def test_email_without_add_token_errors(self, capsys):
        """--email without --add-token should exit with a clear error."""
        with patch.object(sys, "argv", ["claude-swap", "--list", "--email", "u@x.com"]):
            with pytest.raises(SystemExit) as excinfo:
                cli.main()
        assert excinfo.value.code == 2
        assert "--email can only be used with 'add-token'" in capsys.readouterr().err

    def test_add_token_dispatches_to_switcher(self, temp_home: Path, capsys):
        """--add-token with --email should call add_account_from_token."""
        from ccswap.switcher import ClaudeAccountSwitcher

        with patch.object(
            sys, "argv",
            ["claude-swap", "--add-token", "mytoken", "--email", "u@example.com"],
        ), patch.object(
            ClaudeAccountSwitcher, "add_account_from_token"
        ) as mock_add, patch(
            "ccswap.update_check.check_for_update", return_value=None
        ):
            cli.main()

        mock_add.assert_called_once_with(
            token="mytoken", email="u@example.com", slot=None
        )

    def test_add_token_with_slot(self, temp_home: Path, capsys):
        """--add-token --slot should forward slot to add_account_from_token."""
        from ccswap.switcher import ClaudeAccountSwitcher

        with patch.object(
            sys, "argv",
            ["claude-swap", "--add-token", "tok", "--email", "u@example.com", "--slot", "3"],
        ), patch.object(
            ClaudeAccountSwitcher, "add_account_from_token"
        ) as mock_add, patch(
            "ccswap.update_check.check_for_update", return_value=None
        ):
            cli.main()

        mock_add.assert_called_once_with(
            token="tok", email="u@example.com", slot=3
        )

    def test_add_token_in_help(self):
        """The add-token subcommand and the still-visible --email modifier appear."""
        result = subprocess.run(
            [sys.executable, "-m", "ccswap", "--help"],
            capture_output=True,
            text=True,
            env=_subprocess_env(),
        )
        assert "add-token [TOKEN|-]" in result.stdout
        assert "--email" in result.stdout  # modifier flag stays visible


class TestRunCommand:
    """`cswap run` pre-dispatch: parsing, forwarding, and dispatch."""

    @pytest.fixture(autouse=True)
    def _backup_dir(self, tmp_path):
        """An empty backup root: nothing here may depend on settings.json."""
        self.backup_dir = tmp_path

    def _dispatch(self, argv: list[str], **switcher_attrs):
        """Run cli.main() with a fake SessionManager; returns recorded calls."""
        calls = []

        class FakeSessionManager:
            def __init__(self, switcher):
                calls.append(("init", switcher))

            def run(
                self,
                identifier,
                claude_args,
                share=True,
                share_history=None,
                require_session=False,
                *, quiet=False,
            ):
                calls.append((
                    "run", identifier, claude_args, share, share_history,
                    require_session, quiet,
                ))

        with patch("ccswap.session.SessionManager", FakeSessionManager), \
             patch("ccswap.cli.ClaudeAccountSwitcher",
                   return_value=MagicMock(backup_dir=self.backup_dir,
                                          **switcher_attrs)), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch.object(sys, "argv", ["claude-swap", *argv]):
            cli.main()
        return calls

    # share_history is forwarded as typed: None for "neither flag", which
    # SessionManager.run resolves against run.shareHistory (tested there).

    def test_run_dispatches_with_defaults(self):
        calls = self._dispatch(["run", "2"])
        assert ("run", "2", [], True, None, False, False) in calls

    def test_run_quiet_flag(self):
        calls = self._dispatch(["run", "2", "--quiet"])
        assert ("run", "2", [], True, None, False, True) in calls

    @pytest.mark.parametrize("argv, identifier, claude_args", [
        (["2"], "2", ["remote-control"]),
        (["a@b.c", "laptop"], "a@b.c", ["remote-control", "--name", "laptop"]),
        (["2", "-n", "laptop", "-w", "-c"], "2",
         ["remote-control", "--name", "laptop", "--continue", "--spawn", "worktree"]),
        (["2", "--capacity", "4"], "2", ["remote-control", "--capacity", "4"]),
        (["2", "laptop", "--spawn", "worktree", "--", "-d"], "2",
         ["remote-control", "--name", "laptop", "--spawn", "worktree", "-d"]),
    ])
    def test_rc_is_run_with_remote_control_in_front(self, argv, identifier, claude_args):
        calls = self._dispatch(["rc", *argv])
        assert ("run", identifier, claude_args, True, None, False, False) in calls

    def test_rc_has_a_long_name(self):
        calls = self._dispatch(["remote-control", "2"])
        assert ("run", "2", ["remote-control"], True, None, False, False) in calls

    def test_rc_rejects_a_name_given_twice_and_extra_positionals(self):
        for argv in (["rc", "2", "x", "-n", "y"], ["rc", "2", "x", "y"]):
            with pytest.raises(SystemExit) as excinfo:
                self._dispatch(argv)
            assert excinfo.value.code == 2

    def test_run_by_email(self):
        calls = self._dispatch(["run", "user@example.com"])
        assert ("run", "user@example.com", [], True, None, False, False) in calls

    def test_no_share_flag(self):
        calls = self._dispatch(["run", "2", "--no-share"])
        assert ("run", "2", [], False, None, False, False) in calls

    def test_share_history_flag(self):
        calls = self._dispatch(["run", "2", "--share-history"])
        assert ("run", "2", [], True, True, False, False) in calls

    def test_no_share_history_flag(self):
        calls = self._dispatch(["run", "2", "--no-share-history"])
        assert ("run", "2", [], True, False, False, False) in calls

    @pytest.mark.parametrize("stored", ["true", "false"])
    def test_share_history_setting_is_not_resolved_here(self, stored):
        """One reader for run.shareHistory, and it is not the CLI: a second
        one here is how a launcher ends up with its own idea of the default."""
        set_setting(self.backup_dir, "run.shareHistory", stored)
        calls = self._dispatch(["run", "2"])
        assert ("run", "2", [], True, None, False, False) in calls

    def test_require_session_flag(self):
        calls = self._dispatch(["run", "2", "--require-session"])
        assert ("run", "2", [], True, None, True, False) in calls

    def test_tail_forwarded_verbatim(self):
        calls = self._dispatch(["run", "2", "--", "--resume", "--model", "x"])
        assert ("run", "2", ["--resume", "--model", "x"], True, None, False, False) in calls

    def test_tail_may_contain_run_flags(self):
        """Args after `--` are NOT parsed by cswap, even if they look like ours."""
        calls = self._dispatch(["run", "2", "--", "--no-share"])
        assert ("run", "2", ["--no-share"], True, None, False, False) in calls

    def test_run_unknown_flag_errors(self, capsys):
        with patch.object(sys, "argv", ["claude-swap", "run", "2", "--bogus"]):
            with pytest.raises(SystemExit) as excinfo:
                cli.main()
        assert excinfo.value.code == 2

    def test_run_help(self, capsys):
        with patch.object(sys, "argv", ["claude-swap", "run", "--help"]):
            with pytest.raises(SystemExit) as excinfo:
                cli.main()
        assert excinfo.value.code == 0
        out = capsys.readouterr().out
        assert "--no-share" in out
        assert "this terminal only" in out

    def test_main_help_mentions_run(self):
        result = subprocess.run(
            [sys.executable, "-m", "ccswap", "--help"],
            capture_output=True,
            text=True,
            env=_subprocess_env(),
        )
        assert "run 2" in result.stdout

    def test_main_help_mentions_alias(self):
        result = subprocess.run(
            [sys.executable, "-m", "ccswap", "--help"],
            capture_output=True,
            text=True,
            env=_subprocess_env(),
        )
        assert "alias <num|email>" in result.stdout

    def test_main_help_mentions_guard(self):
        result = subprocess.run(
            [sys.executable, "-m", "ccswap", "--help"],
            capture_output=True,
            text=True,
            env=_subprocess_env(),
        )
        assert "guard serve" in result.stdout
        assert "guard status" in result.stdout

    def test_session_error_exits_cleanly(self, capsys):
        class FailingSessionManager:
            def __init__(self, switcher):
                pass

            def run(
                self,
                identifier,
                claude_args,
                share=True,
                share_history=None,
                require_session=False,
                *, quiet=False,
            ):
                from ccswap.exceptions import SessionError

                raise SessionError("boom")

        with patch("ccswap.session.SessionManager", FailingSessionManager), \
             patch("ccswap.cli.ClaudeAccountSwitcher",
                   return_value=MagicMock(backup_dir=self.backup_dir)), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch.object(sys, "argv", ["claude-swap", "run", "2"]):
            with pytest.raises(SystemExit) as excinfo:
                cli.main()

        assert excinfo.value.code == 1
        assert "boom" in capsys.readouterr().err

    def test_whatever_the_launch_prints_goes_to_stderr(self, capsys):
        """Stdout is claude's. A notice from anywhere on the way to the
        launch, however it is printed, must not land in it."""

        class PrintingSessionManager:
            def __init__(self, switcher):
                pass

            def run(self, identifier, claude_args, **kwargs):
                print("a bootstrap notice")
                warning("a bootstrap warning")

        with patch("ccswap.session.SessionManager", PrintingSessionManager), \
             patch("ccswap.cli.ClaudeAccountSwitcher",
                   return_value=MagicMock(backup_dir=self.backup_dir)), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch.object(sys, "argv", ["claude-swap", "run", "2"]):
            cli.main()

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "a bootstrap notice" in captured.err
        assert "a bootstrap warning" in captured.err

    @pytest.mark.parametrize(
        "unbuffered", [False, True], ids=["buffered", "unbuffered"]
    )
    def test_real_handoff_leaves_stdout_to_claude(self, tmp_path, unbuffered):
        """Through the real handoff, a piped stdout carries claude's output
        and nothing else, and the launch notice still arrives, on stderr.

        Unbuffered is the case that puts a stdout notice in front of claude's
        output; buffered is the one where a POSIX exec drops it.
        """
        fake_claude = tmp_path / "claude.py"
        fake_claude.write_text(
            'import json, sys\nprint(json.dumps({"args": sys.argv[1:]}))\n'
        )
        # An unmapped directory launches the default login, which reads no
        # credential on the way, so the stub needs nothing account-shaped.
        script = textwrap.dedent("""\
            import sys
            from pathlib import Path
            from types import SimpleNamespace
            from unittest.mock import patch

            from ccswap import cli

            switcher = SimpleNamespace(
                backup_dir=Path.cwd(),
                _logger=None,
                account_for_directory=lambda cwd: (None, None, ""),
                _is_running_in_container=lambda: True,
            )
            argv = ["cswap", "run", "--", sys.argv[1], "--output-format", "stream-json"]
            # Python stands in for claude; the handoff itself is the real one.
            with patch("ccswap.cli.ClaudeAccountSwitcher", return_value=switcher), \\
                 patch("ccswap.session.shutil.which", return_value=sys.executable), \\
                 patch.object(sys, "argv", argv):
                cli.main()
        """)
        env = _subprocess_env(NO_COLOR="1", PYTHONIOENCODING="utf-8")
        env.pop("PYTHONUNBUFFERED", None)
        if unbuffered:
            env["PYTHONUNBUFFERED"] = "1"
        result = subprocess.run(
            [sys.executable, "-c", script, str(fake_claude)],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )

        assert result.returncode == 0, result.stderr
        assert [json.loads(line) for line in result.stdout.splitlines()] == [
            {"args": ["--output-format", "stream-json"]}
        ]
        assert "No account mapped" in result.stderr


class TestSubcommandAliases:
    """Memorable subcommands (`cswap switch`, `cswap list`, ...) → classic flags."""

    def test_translate_is_noop_for_flags(self):
        """argv that already uses --flags is passed through untouched."""
        assert cli._translate_subcommand(["--list"]) == ["--list"]
        assert cli._translate_subcommand(["--switch", "--json"]) == ["--switch", "--json"]
        assert cli._translate_subcommand([]) == []

    def test_translate_bare_switch_rotates(self):
        assert cli._translate_subcommand(["switch"]) == ["--switch"]
        assert cli._translate_subcommand(["switch", "--strategy", "best"]) == [
            "--switch", "--strategy", "best",
        ]

    def test_translate_switch_with_target(self):
        assert cli._translate_subcommand(["switch", "2"]) == ["--switch-to", "2"]
        assert cli._translate_subcommand(["switch", "u@x.com", "--json"]) == [
            "--switch-to", "u@x.com", "--json",
        ]

    def test_translate_simple_verbs_and_aliases(self):
        assert cli._translate_subcommand(["list"]) == ["--list"]
        assert cli._translate_subcommand(["ls"]) == ["--list"]
        assert cli._translate_subcommand(["status"]) == ["--status"]
        assert cli._translate_subcommand(["add"]) == ["--add-account"]
        assert cli._translate_subcommand(["rm", "2"]) == ["--remove-account", "2"]
        assert cli._translate_subcommand(["upgrade"]) == ["--upgrade"]
        assert cli._translate_subcommand(["update"]) == ["--upgrade"]
        assert cli._translate_subcommand(["menubar"]) == ["--menubar"]

    def test_translate_value_verbs_pass_through_extra_flags(self):
        assert cli._translate_subcommand(["export", "b.cswap", "--full"]) == [
            "--export", "b.cswap", "--full",
        ]
        assert cli._translate_subcommand(["add-token", "sk-tok", "--slot", "3"]) == [
            "--add-token", "sk-tok", "--slot", "3",
        ]

    def test_translate_unknown_verb_unchanged(self):
        """An unrecognized first token is left for the parser to reject."""
        assert cli._translate_subcommand(["bogus"]) == ["bogus"]

    def test_switch_subcommand_dispatches_switch_to(self):
        """`cswap switch 2` reaches switch_to("2")."""
        with patch("ccswap.cli.ClaudeAccountSwitcher") as switcher_cls, \
             patch.object(sys, "argv", ["claude-swap", "switch", "2"]), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch("ccswap.update_check.check_for_update", return_value=None):
            cli.main()
        switcher_cls.return_value.switch_to.assert_called_once_with(
            "2", json_output=False, force=False
        )

    def test_bare_switch_subcommand_dispatches_switch(self):
        """`cswap switch` reaches switch() (rotate)."""
        with patch("ccswap.cli.ClaudeAccountSwitcher") as switcher_cls, \
             patch.object(sys, "argv", ["claude-swap", "switch"]), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch("ccswap.update_check.check_for_update", return_value=None):
            cli.main()
        switcher_cls.return_value.switch.assert_called_once_with(
            strategy=None, json_output=False, models=(), model_source=None
        )

    def test_list_subcommand_with_json(self):
        """`cswap list --json` reaches list_accounts(json_output=True)."""
        payload = {"schemaVersion": 1, "accounts": []}
        with patch("ccswap.cli.ClaudeAccountSwitcher") as switcher_cls, \
             patch.object(sys, "argv", ["claude-swap", "list", "--json"]), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch("ccswap.update_check.check_for_update", return_value=None):
            switcher_cls.return_value.list_accounts.return_value = payload
            cli.main()
        switcher_cls.return_value.list_accounts.assert_called_once_with(
            show_token_status=False, json_output=True, sort=None,
        )

    def test_codex_switch_subcommand_dispatches_to_codex_provider(self, capsys):
        with patch("ccswap.cli.CodexAccountSwitcher") as switcher_cls, \
             patch.object(sys, "argv", ["claude-swap", "codex", "switch", "2", "--json"]):
            switcher_cls.return_value.switch_to.return_value = {"switched": True}
            cli.main()

        switcher_cls.return_value.switch_to.assert_called_once_with(
            "2", json_output=True
        )
        assert json.loads(capsys.readouterr().out) == {"switched": True}

    def test_codex_switch_missing_account_returns_json_error(self, monkeypatch, capsys):
        monkeypatch.setattr(sys, "argv", ["ccswap", "codex", "switch", "missing", "--json"])
        with pytest.raises(SystemExit) as raised:
            cli.main()
        assert raised.value.code == 1
        output = capsys.readouterr()
        assert output.err == ""
        payload = json.loads(output.out)
        assert payload["schemaVersion"] == 1
        assert payload["error"]["type"] == "AccountNotFoundError"
        assert "missing" in payload["error"]["message"]

    def test_codex_auto_startup_error_is_one_json_line(self, capsys):
        from ccswap.exceptions import ConfigError

        with patch.object(cli, "CodexAccountSwitcher", side_effect=ConfigError("Invalid settings")):
            with pytest.raises(SystemExit) as raised:
                cli._codex_command(["auto", "--once", "--json"])
        assert raised.value.code == 1
        output = capsys.readouterr()
        assert output.err == ""
        assert len(output.out.splitlines()) == 1
        assert json.loads(output.out)["error"] == {
            "type": "ConfigError", "message": "Invalid settings",
        }

    @pytest.mark.parametrize("strategy", ["best", "next-available", "consume-first"])
    def test_codex_switch_strategy_dispatch(self, strategy):
        argv = ["ccswap", "codex", "switch", "--strategy", strategy, "--json"]
        with patch("ccswap.cli.CodexAccountSwitcher") as switcher_cls, \
             patch.object(sys, "argv", argv):
            switcher_cls.return_value.switch.return_value = {"switched": False}
            cli.main()
        switcher_cls.return_value.switch.assert_called_once_with(
            strategy=strategy, json_output=True
        )

    def test_codex_switch_strategy_rejects_explicit_account(self, capsys):
        with patch("ccswap.cli.CodexAccountSwitcher") as switcher_cls, \
             patch.object(sys, "argv", ["ccswap", "codex", "switch", "2", "--strategy", "best"]):
            with pytest.raises(SystemExit) as exc:
                cli.main()
        assert exc.value.code == 2
        assert "--strategy can only be used with bare 'switch'" in capsys.readouterr().err
        switcher_cls.assert_not_called()

    def test_codex_usage_subcommand_dispatches_to_codex_provider(self):
        with patch("ccswap.cli.CodexAccountSwitcher") as switcher_cls, \
             patch.object(sys, "argv", ["ccswap", "codex", "usage", "--json"]):
            cli.main()

        switcher_cls.return_value.usage_status.assert_called_once_with(json_output=True)

    def test_run_subcommand_still_dispatches(self, tmp_path):
        """`cswap run 2` keeps reaching the session pre-dispatch (not translated)."""
        calls = []

        class FakeSessionManager:
            def __init__(self, switcher):
                pass

            def run(
                self,
                identifier,
                claude_args,
                share=True,
                share_history=None,
                require_session=False,
                *, quiet=False,
            ):
                calls.append((identifier, claude_args, share))

        with patch("ccswap.session.SessionManager", FakeSessionManager), \
             patch("ccswap.cli.ClaudeAccountSwitcher",
                   return_value=MagicMock(backup_dir=tmp_path)), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch.object(sys, "argv", ["claude-swap", "run", "2"]):
            cli.main()
        assert calls == [("2", [], True)]

    def test_help_subcommand_prints_help(self):
        """`cswap help` exits 0 and prints help (with subcommand docs)."""
        result = subprocess.run(
            [sys.executable, "-m", "ccswap", "help"],
            capture_output=True,
            text=True,
            env=_subprocess_env(),
        )
        assert result.returncode == 0
        assert "Multi-Account Switcher" in result.stdout
        assert "Commands:" in result.stdout
        assert "keep working" in result.stdout


class TestJsonOutputCli:
    """CLI wiring for ``--json``: validation, single serialization, error envelope."""

    def test_json_rejected_without_supported_command(self, capsys):
        """--purge --json is rejected (bare --json instead hits the required-group error)."""
        with patch.object(sys, "argv", ["claude-swap", "--purge", "--json"]):
            with pytest.raises(SystemExit) as excinfo:
                cli.main()
        assert excinfo.value.code == 2
        assert "--json can only be used with" in capsys.readouterr().err

    def test_token_status_with_json_rejected(self, capsys):
        with patch.object(sys, "argv", ["claude-swap", "--list", "--token-status", "--json"]):
            with pytest.raises(SystemExit) as excinfo:
                cli.main()
        assert excinfo.value.code == 2
        assert "--token-status cannot be combined with --json" in capsys.readouterr().err

    def test_list_json_single_provider_emits_bare_payload(self, capsys):
        """`list --provider claude --json` keeps the old Claude-only shape."""
        payload = {"schemaVersion": 1, "activeAccountNumber": None, "accounts": []}
        with patch("ccswap.cli.ClaudeAccountSwitcher") as switcher_cls, \
             patch.object(sys, "argv",
                          ["claude-swap", "--list", "--provider", "claude", "--json"]), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch("ccswap.update_check.check_for_update", return_value=None):
            switcher_cls.return_value.list_accounts.return_value = payload
            cli.main()

        switcher_cls.return_value.list_accounts.assert_called_once_with(
            show_token_status=False, json_output=True, sort=None,
        )
        out = capsys.readouterr().out
        assert json.loads(out) == payload  # exactly one JSON object, no extra text

    def test_list_json_merges_both_providers_by_default(self, capsys, provider_factory):
        """`list --json` (no --provider) nests both providers under one object."""
        claude_payload = {"schemaVersion": 1, "activeAccountNumber": None, "accounts": []}
        codex_payload = {"provider": "codex", "activeAccountNumber": None, "accounts": []}
        codex_cls = provider_factory("codex", MagicMock())
        with patch("ccswap.cli.ClaudeAccountSwitcher") as claude_cls, \
             patch.object(sys, "argv", ["claude-swap", "--list", "--json"]), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch("ccswap.update_check.check_for_update", return_value=None):
            claude_cls.return_value.list_accounts.return_value = claude_payload
            codex_cls.return_value.list_payload.return_value = codex_payload
            cli.main()

        out = json.loads(capsys.readouterr().out)
        # `providers` is the additive registry view; the v1 sections stay as-is.
        assert [p["id"] for p in out.pop("providers")] == ["claude", "codex", "agy", "opencode-ultra", "grok"]
        assert out == {
            "claude": claude_payload,
            "codex": codex_payload,
            "agy": {"schemaVersion": 1, "provider": "agy", "activeAccountNumber": None, "accounts": []},
            "opencode-ultra": {
                "schemaVersion": 1,
                "provider": "opencode-ultra",
                "activeAccountNumber": None,
                "accounts": [],
                "creditKeys": [],
            },
            "grok": {"schemaVersion": 1, "provider": "grok", "activeAccountNumber": None, "accounts": []},
        }

    def test_list_json_failing_provider_is_null_with_error(self, capsys, provider_factory):
        claude_payload = {"schemaVersion": 1, "activeAccountNumber": 1,
                          "accounts": [{"number": 1}]}
        codex_cls = provider_factory("codex", MagicMock())
        with patch("ccswap.cli.ClaudeAccountSwitcher") as claude_cls, \
             patch.object(sys, "argv", ["claude-swap", "--list", "--json"]), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch("ccswap.update_check.check_for_update", return_value=None):
            claude_cls.return_value.list_accounts.return_value = claude_payload
            codex_cls.return_value.list_payload.side_effect = RuntimeError("codex broke")
            with pytest.raises(SystemExit) as raised:
                cli.main()  # claude and agy still listed, but the exit code reports codex
            assert raised.value.code == 1

        out = json.loads(capsys.readouterr().out)
        assert out["codex"] is None and out["claude"] == claude_payload
        by_id = {p["id"]: p for p in out["providers"]}
        assert by_id["codex"]["error"] == "codex broke"
        assert by_id["codex"]["accounts"] == []
        assert by_id["codex"]["activeAccountNumber"] is None
        assert by_id["claude"]["error"] is None
        assert by_id["claude"]["accounts"] == [{"number": 1}]
        assert by_id["agy"]["error"] is None

    def test_switch_json_forwarded_and_serialized(self, capsys):
        payload = {"schemaVersion": 1, "switched": True}
        with patch("ccswap.cli.ClaudeAccountSwitcher") as switcher_cls, \
             patch.object(sys, "argv", ["claude-swap", "--switch", "--json"]), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch("ccswap.update_check.check_for_update", return_value=None):
            switcher_cls.return_value.switch.return_value = payload
            cli.main()

        switcher_cls.return_value.switch.assert_called_once_with(
            strategy=None, json_output=True, models=(), model_source=None,
        )
        assert json.loads(capsys.readouterr().out) == payload

    def test_switch_json_carries_model_fields_when_in_effect(self, capsys):
        """Additive models/modelSource fields make a model-steered pick
        auditable from scripts too."""
        payload = {"schemaVersion": 1, "switched": True}
        with patch("ccswap.cli.ClaudeAccountSwitcher") as switcher_cls, \
             patch.object(sys, "argv", [
                 "claude-swap", "--switch", "--strategy", "best",
                 "--model", "Fable", "--json",
             ]), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch("ccswap.update_check.check_for_update", return_value=None):
            switcher_cls.return_value.switch.return_value = payload
            cli.main()

        out = json.loads(capsys.readouterr().out)
        assert out["models"] == ["Fable"]
        assert out["modelSource"] == "cli"
        assert out["switched"] is True

    def test_error_envelope_on_stdout_with_exit_1(self, capsys):
        from ccswap.exceptions import ConfigError

        with patch("ccswap.cli.ClaudeAccountSwitcher") as switcher_cls, \
             patch.object(sys, "argv", ["claude-swap", "--status", "--json"]), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch("ccswap.update_check.check_for_update", return_value=None):
            switcher_cls.return_value.status.side_effect = ConfigError("nope")
            with pytest.raises(SystemExit) as excinfo:
                cli.main()

        assert excinfo.value.code == 1
        captured = capsys.readouterr()
        envelope = json.loads(captured.out)  # error went to stdout as JSON
        assert envelope["error"] == {"type": "ConfigError", "message": "nope"}
        assert captured.err == ""  # nothing on stderr in JSON mode


def _closed_pipe():
    """A text stream on a pipe nobody reads, line-buffered like stderr."""
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    return os.fdopen(write_fd, "w", buffering=1)


class TestAutoCommand:
    """`cswap auto` pre-dispatch: parsing, settings merge, exit codes, JSONL."""

    class FakeEngine:
        instances: list = []
        tick_outcome = None  # set per test (TickOutcome)

        def __init__(self, switcher, settings, on_event, *, dry_run=False,
                     state_path=None, clock=None):
            self.switcher = switcher
            self.settings = settings
            self.on_event = on_event
            self.dry_run = dry_run
            type(self).instances.append(self)

        def tick(self):
            from ccswap.autoswitch import TickOutcome

            return type(self).tick_outcome or TickOutcome.NO_ACTION

        def claim(self):
            pass

        def run_loop(self):
            return 0

        def stop(self):
            pass

    @pytest.fixture(autouse=True)
    def _fresh_fake(self, monkeypatch):
        monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
        self.FakeEngine.instances = []
        self.FakeEngine.tick_outcome = None

    def _run(self, argv: list[str], temp_home):
        with patch("ccswap.autoswitch.AutoSwitchEngine", self.FakeEngine), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch.object(sys, "argv", ["claude-swap", "auto", *argv]):
            with pytest.raises(SystemExit) as excinfo:
                cli.main()
        return excinfo.value.code

    def test_once_exit_code_switched(self, temp_home):
        from ccswap.autoswitch import TickOutcome

        self.FakeEngine.tick_outcome = TickOutcome.SWITCHED
        assert self._run(["--once"], temp_home) == 0

    def test_once_exit_code_no_action(self, temp_home):
        from ccswap.autoswitch import TickOutcome

        self.FakeEngine.tick_outcome = TickOutcome.NO_ACTION
        assert self._run(["--once"], temp_home) == 2

    def test_once_exit_code_blocked(self, temp_home):
        from ccswap.autoswitch import TickOutcome

        self.FakeEngine.tick_outcome = TickOutcome.BLOCKED
        assert self._run(["--once"], temp_home) == 3

    @pytest.mark.parametrize(
        "argv, code",
        [(["--once", "--json"], 2), ([], 0)],
        ids=["once", "loop"],
    )
    def test_closed_output_pipes_keep_the_exit_code(
        self, temp_home, monkeypatch, argv, code
    ):
        from ccswap.autoswitch import NoSwitchEvent, TickOutcome

        def emit(engine):
            # The engine drops its consumer's error; the text stays buffered.
            with contextlib.suppress(OSError):
                engine.on_event(NoSwitchEvent(reason="below-threshold"))

        def tick(engine):
            emit(engine)
            return TickOutcome.NO_ACTION

        def run_loop(engine):
            emit(engine)
            return 0

        monkeypatch.setattr(self.FakeEngine, "tick", tick)
        monkeypatch.setattr(self.FakeEngine, "run_loop", run_loop)
        with _closed_pipe() as stdout, _closed_pipe() as stderr:
            monkeypatch.setattr(sys, "stdout", stdout)
            monkeypatch.setattr(sys, "stderr", stderr)
            assert self._run(argv, temp_home) == code
            stdout.flush()  # Python does this again at exit
            stderr.flush()

    def test_ctrl_c_with_a_closed_stdout_pipe_exits_130(
        self, temp_home, monkeypatch
    ):
        def run_loop(engine):
            raise KeyboardInterrupt

        monkeypatch.setattr(self.FakeEngine, "run_loop", run_loop)
        with _closed_pipe() as stdout:
            monkeypatch.setattr(sys, "stdout", stdout)
            assert self._run([], temp_home) == 130
            stdout.flush()

    @pytest.mark.parametrize(
        "argv", [["--once", "--json"], ["--once"]], ids=["once-json", "once"]
    )
    def test_switcher_error_with_closed_output_pipes_exits_1(
        self, temp_home, monkeypatch, argv
    ):
        from ccswap.exceptions import ConfigError

        with _closed_pipe() as stdout, _closed_pipe() as stderr:
            monkeypatch.setattr(sys, "stdout", stdout)
            monkeypatch.setattr(sys, "stderr", stderr)
            with patch("ccswap.cli.ClaudeAccountSwitcher",
                       side_effect=ConfigError("nope")):
                assert self._run(argv, temp_home) == 1
            stdout.flush()  # Python does this again at exit
            stderr.flush()

    def test_loop_mode_returns_loop_exit(self, temp_home):
        assert self._run([], temp_home) == 0

    def test_loop_prints_account_dialog_hint_once_and_not_for_json_once_or_dry_run(
        self, temp_home, monkeypatch, capsys
    ):
        monkeypatch.delenv("CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG", raising=False)
        self._run([], temp_home)
        assert "claude.disableAccountDialog" in capsys.readouterr().err
        for argv in (["--json"], ["--once"], ["--dry-run"]):
            self._run(argv, temp_home)
            assert "disableAccountDialog" not in capsys.readouterr().err
        assert self.FakeEngine.instances  # loop path constructed the engine

    def test_flags_override_settings_json(self, temp_home):
        from ccswap.paths import get_backup_root

        backup = get_backup_root()
        backup.mkdir(parents=True, exist_ok=True)
        (backup / "settings.json").write_text(json.dumps({
            "schemaVersion": 1,
            "autoswitch": {"threshold": 80.0, "cooldownSeconds": 42.0},
        }))
        self._run(["--once", "--threshold", "60"], temp_home)
        engine = self.FakeEngine.instances[-1]
        assert engine.settings.threshold == 60.0     # CLI wins
        assert engine.settings.cooldown_seconds == 42.0  # settings.json kept

    def test_weekly_threshold_flag_overrides_settings_json(self, temp_home):
        from ccswap.paths import get_backup_root

        backup = get_backup_root()
        backup.mkdir(parents=True, exist_ok=True)
        (backup / "settings.json").write_text(json.dumps({
            "schemaVersion": 1,
            "autoswitch": {"threshold": 90.0, "weeklyThreshold": 95.0},
        }))
        self._run(["--once", "--weekly-threshold", "97"], temp_home)
        engine = self.FakeEngine.instances[-1]
        assert engine.settings.weekly_threshold == 97.0  # CLI wins
        assert engine.settings.threshold == 90.0         # settings.json kept

    def test_threshold_flag_keeps_the_configured_weekly_line(self, temp_home):
        """Both lines come from the one settings object the engine holds —
        `--threshold 85` must not drop a configured weekly line (the anchor
        bug yunjeongiya hit on #355 came from two sources of truth)."""
        from ccswap.paths import get_backup_root

        backup = get_backup_root()
        backup.mkdir(parents=True, exist_ok=True)
        (backup / "settings.json").write_text(json.dumps({
            "schemaVersion": 1,
            "autoswitch": {"threshold": 90.0, "weeklyThreshold": 97.0},
        }))
        self._run(["--once", "--threshold", "85"], temp_home)
        engine = self.FakeEngine.instances[-1]
        assert (engine.settings.threshold, engine.settings.weekly_threshold) == (85.0, 97.0)

    def test_auto_help_mentions_the_weekly_line(self, temp_home, capsys):
        with patch("os.geteuid", return_value=1000, create=True), \
             patch.object(sys, "argv", ["claude-swap", "auto", "--help"]):
            with pytest.raises(SystemExit) as excinfo:
                cli.main()
        assert excinfo.value.code == 0
        out = capsys.readouterr().out
        assert "--weekly-threshold" in out
        assert "switch at 90% used" in out  # the epilog's % renders literally

    def test_dry_run_forwarded(self, temp_home):
        self._run(["--once", "--dry-run"], temp_home)
        assert self.FakeEngine.instances[-1].dry_run is True

    def test_json_stdout_is_pure_jsonl(self, temp_home, capsys):
        from ccswap.autoswitch import NoSwitchEvent, TickOutcome

        class EmittingEngine(self.FakeEngine):
            def tick(self):
                self.on_event(NoSwitchEvent(reason="below-threshold"))
                self.on_event(NoSwitchEvent(reason="cooldown"))
                return TickOutcome.NO_ACTION

        with patch("ccswap.autoswitch.AutoSwitchEngine", EmittingEngine), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch.object(sys, "argv", ["claude-swap", "auto", "--once", "--json"]):
            with pytest.raises(SystemExit):
                cli.main()
        lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
        assert len(lines) == 2
        for line in lines:
            payload = json.loads(line)
            assert payload["event"] == "no-switch"
            assert payload["schemaVersion"] == 1

    def _run_with_agy(self, argv, temp_home):
        from ccswap.autoswitch import NoSwitchEvent

        class FakeAgyEngine(self.FakeEngine):
            instances: list = []

            def tick(self):
                self.on_event(NoSwitchEvent(reason="below-threshold"))
                return super().tick()

        with patch("ccswap.agy_autoswitch.AgyAutoSwitchEngine", FakeAgyEngine):
            code = self._run(argv, temp_home)
        return code, FakeAgyEngine.instances

    def test_antigravity_is_off_by_default(self, temp_home):
        _, agy_engines = self._run_with_agy(["--once"], temp_home)
        assert agy_engines == []

    def test_antigravity_once_ticks_both_and_keeps_claude_exit_code(
        self, temp_home, capsys
    ):
        from ccswap.autoswitch import TickOutcome

        self.FakeEngine.tick_outcome = TickOutcome.SWITCHED
        code, agy_engines = self._run_with_agy(
            ["--once", "--antigravity", "--dry-run"], temp_home
        )
        assert code == 0
        assert len(agy_engines) == 1
        assert agy_engines[0].dry_run is True
        assert agy_engines[0].settings is self.FakeEngine.instances[0].settings
        assert "Antigravity: no switch: below-threshold" in capsys.readouterr().out

    def test_antigravity_setting_enables_it_and_json_tags_the_provider(
        self, temp_home, capsys
    ):
        from ccswap.paths import get_backup_root

        backup = get_backup_root()
        backup.mkdir(parents=True, exist_ok=True)
        (backup / "settings.json").write_text(json.dumps({
            "schemaVersion": 1, "autoswitch": {"antigravity": True},
        }))
        _, agy_engines = self._run_with_agy(["--once", "--json"], temp_home)
        assert len(agy_engines) == 1
        payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert payload["provider"] == "agy"
        assert payload["event"] == "no-switch"
        _, agy_engines = self._run_with_agy(["--once", "--no-antigravity"], temp_home)
        assert agy_engines == []

    def _run_with_side_engines(self, argv, temp_home):
        from ccswap.autoswitch import NoSwitchEvent

        class FakeAgyEngine(self.FakeEngine):
            instances: list = []

        class FakeCodexEngine(self.FakeEngine):
            instances: list = []

            def tick(self):
                self.on_event(NoSwitchEvent(reason="below-threshold"))
                return super().tick()

        with patch("ccswap.agy_autoswitch.AgyAutoSwitchEngine", FakeAgyEngine), \
             patch("ccswap.codex_autoswitch.CodexAutoSwitchEngine", FakeCodexEngine):
            code = self._run(argv, temp_home)
        return code, FakeAgyEngine.instances, FakeCodexEngine.instances

    def test_codex_is_off_by_default(self, temp_home):
        _, _, codex_engines = self._run_with_side_engines(["--once"], temp_home)
        assert codex_engines == []

    def test_codex_once_ticks_it_and_keeps_claude_exit_code(self, temp_home, capsys):
        from ccswap.autoswitch import TickOutcome

        self.FakeEngine.tick_outcome = TickOutcome.SWITCHED
        code, agy, codex_engines = self._run_with_side_engines(
            ["--once", "--codex", "--dry-run"], temp_home
        )
        assert code == 0
        assert agy == []
        assert len(codex_engines) == 1
        assert codex_engines[0].dry_run is True
        assert codex_engines[0].settings is self.FakeEngine.instances[0].settings
        assert "Codex: no switch: below-threshold" in capsys.readouterr().out

    @pytest.mark.parametrize("flags,watches", [
        (["--codex"], 1), (["--codex", "--dry-run"], 0), (["--no-codex"], 0),
    ])
    def test_once_leaves_a_codex_session_watcher(self, temp_home, monkeypatch, flags, watches):
        spawned = []
        monkeypatch.setattr(cli, "_spawn_codex_reload_retry", lambda: spawned.append(1))
        self._run_with_side_engines(["--once", *flags], temp_home)
        assert len(spawned) == watches

    @pytest.mark.parametrize("flags,watches", [([], 1), (["--dry-run"], 0)])
    def test_codex_auto_once_leaves_a_session_watcher(
        self, temp_home, monkeypatch, flags, watches
    ):
        from ccswap.autoswitch import TickOutcome

        spawned = []
        monkeypatch.setattr(cli, "_spawn_codex_reload_retry", lambda: spawned.append(1))
        with patch.object(cli, "CodexAccountSwitcher") as switcher, \
             patch("ccswap.codex_autoswitch.CodexAutoSwitchEngine") as engine, \
             patch.object(cli, "_claim_or_exit"), pytest.raises(SystemExit):
            switcher.return_value.backup_dir = temp_home
            engine.return_value.tick.return_value = TickOutcome.SWITCHED
            cli._codex_command(["auto", "--once", *flags])
        assert len(spawned) == watches

    def test_codex_setting_enables_it_beside_antigravity_and_tags_json(
        self, temp_home, capsys
    ):
        from ccswap.paths import get_backup_root

        backup = get_backup_root()
        backup.mkdir(parents=True, exist_ok=True)
        (backup / "settings.json").write_text(json.dumps({
            "schemaVersion": 1,
            "autoswitch": {"codex": True, "antigravity": True},
        }))
        _, agy, codex_engines = self._run_with_side_engines(["--once", "--json"], temp_home)
        assert len(agy) == 1
        assert len(codex_engines) == 1
        payloads = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
        assert {"provider": "codex", "event": "no-switch"}.items() <= payloads[-1].items()
        _, _, codex_engines = self._run_with_side_engines(["--once", "--no-codex"], temp_home)
        assert codex_engines == []

    def test_codex_loop_runs_in_its_own_thread_and_stops_with_claude(
        self, temp_home, monkeypatch, capsys
    ):
        import threading

        seen: dict = {}

        class CodexEngine(self.FakeEngine):
            def run_loop(self):
                seen["thread"] = threading.current_thread().name
                return 0

            def stop(self):
                seen["stopped"] = True

        monkeypatch.setattr("ccswap.autoswitch.AutoSwitchEngine", self.FakeEngine)
        monkeypatch.setattr("ccswap.codex_autoswitch.CodexAutoSwitchEngine", CodexEngine)
        monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
        monkeypatch.setattr(sys, "argv", ["ccswap", "auto", "--codex"])
        with pytest.raises(SystemExit) as exited:
            cli.main()
        assert exited.value.code == 0
        assert seen == {"thread": "ccswap-codex-auto", "stopped": True}
        assert "Codex on" in capsys.readouterr().out

    @pytest.mark.parametrize(("flag", "saved", "expected", "label"), [
        ("--remaining", "used", "12%", "left"),
        ("--used", "remaining", "88%", "used"),
    ])
    def test_antigravity_loop_honors_quota_flag_and_live_labels(
        self, temp_home, monkeypatch, capsys, flag, saved, expected, label
    ):
        from ccswap.autoswitch import PollEvent
        from ccswap.paths import get_backup_root

        root = get_backup_root()
        set_setting(root, "ui.quotaDisplay", saved)
        set_setting(root, "ui.quotaLabels", "none")

        class AgyEngine(self.FakeEngine):
            def run_loop(self):
                event = PollEvent({"number": 1, "email": "agy@example.com"}, {"1": 12}, 90)
                self.on_event(event)
                set_setting(root, "ui.quotaLabels", "both")
                self.on_event(event)
                return 0

        monkeypatch.setattr("ccswap.autoswitch.AutoSwitchEngine", self.FakeEngine)
        monkeypatch.setattr("ccswap.agy_autoswitch.AgyAutoSwitchEngine", AgyEngine)
        monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
        monkeypatch.setattr(sys, "argv", ["ccswap", flag, "auto", "--antigravity"])
        with pytest.raises(SystemExit) as exited:
            cli.main()
        assert exited.value.code == 0
        lines = [line for line in capsys.readouterr().out.splitlines() if "Antigravity:" in line]
        assert len(lines) == 2
        assert f"(agy@example.com): {expected} (switch at" in lines[0]
        assert f"(agy@example.com): {expected} {label} (switch at" in lines[1]

    def test_json_lines_stay_whole_with_both_engines_emitting(
        self, temp_home, monkeypatch
    ):
        """The Claude loop and the Antigravity thread emit at the same time;
        every `--json` line must still be exactly one object."""
        import threading
        import time

        from ccswap.autoswitch import NoSwitchEvent

        class SlowStdout:
            """Yields between writes, so a split print() would interleave."""

            def __init__(self):
                self.chunks: list[str] = []

            def write(self, text):
                time.sleep(0.0005)
                self.chunks.append(text)
                return len(text)

            def flush(self):
                pass

        out = SlowStdout()
        monkeypatch.setattr(sys, "stdout", out)
        go = threading.Barrier(2)

        def burst(engine, reason):
            go.wait(timeout=5)
            for _ in range(40):
                engine.on_event(NoSwitchEvent(reason=reason))
            return 0

        class ClaudeEngine(self.FakeEngine):
            def run_loop(self):
                code = burst(self, "below-threshold")
                time.sleep(0.05)  # let the agy burst finish too
                return code

        class AgyEngine(self.FakeEngine):
            instances: list = []

            def run_loop(self):
                return burst(self, "cooldown")

        with patch("ccswap.autoswitch.AutoSwitchEngine", ClaudeEngine), \
             patch("ccswap.agy_autoswitch.AgyAutoSwitchEngine", AgyEngine), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch.object(sys, "argv",
                          ["claude-swap", "auto", "--json", "--antigravity"]):
            with pytest.raises(SystemExit) as excinfo:
                cli.main()
        assert excinfo.value.code == 0
        lines = "".join(out.chunks).splitlines()
        assert len(lines) == 80
        payloads = [json.loads(line) for line in lines]
        assert sum(p.get("provider") == "agy" for p in payloads) == 40

    def _run_with_slow_agy_tick(self, temp_home, claude_run_loop):
        """Antigravity's loop is mid-tick when Claude's loop ends."""
        import threading
        import time

        state = {"tick_done": False}
        in_tick = threading.Event()

        class AgyEngine(self.FakeEngine):
            instances: list = []

            def __init__(self, *a, **kw):
                super().__init__(*a, **kw)
                self.stopped = threading.Event()

            def stop(self):
                self.stopped.set()

            def run_loop(self):
                in_tick.set()
                self.stopped.wait(timeout=5)
                time.sleep(0.2)  # the tick finishes after stop() is asked
                state["tick_done"] = True
                return 0

        class ClaudeEngine(self.FakeEngine):
            def run_loop(self):
                assert in_tick.wait(timeout=5)
                return claude_run_loop()

        with patch("ccswap.autoswitch.AutoSwitchEngine", ClaudeEngine), \
             patch("ccswap.agy_autoswitch.AgyAutoSwitchEngine", AgyEngine), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch.object(sys, "argv", ["claude-swap", "auto", "--antigravity"]):
            with pytest.raises(SystemExit) as excinfo:
                cli.main()
        return excinfo.value.code, state["tick_done"]

    def test_shutdown_waits_for_the_in_flight_antigravity_tick(self, temp_home):
        code, tick_done = self._run_with_slow_agy_tick(temp_home, lambda: 0)
        assert code == 0
        assert tick_done

    def test_shutdown_says_it_is_waiting_on_a_slow_antigravity_tick(
        self, temp_home, capsys, monkeypatch
    ):
        monkeypatch.setattr(cli, "_SIDE_STOP_GRACE_S", 0.0)
        code, tick_done = self._run_with_slow_agy_tick(temp_home, lambda: 0)
        assert code == 0
        assert tick_done
        assert "Waiting for the Antigravity check to finish" in capsys.readouterr().out

    def test_ctrl_c_waits_for_the_in_flight_antigravity_tick(self, temp_home):
        def interrupted():
            raise KeyboardInterrupt

        code, tick_done = self._run_with_slow_agy_tick(temp_home, interrupted)
        assert code == 130
        assert tick_done

    def test_unknown_flag_errors(self, temp_home, capsys):
        with patch.object(sys, "argv", ["claude-swap", "auto", "--bogus"]):
            with pytest.raises(SystemExit) as excinfo:
                cli.main()
        assert excinfo.value.code == 2

    def test_auto_help(self, capsys):
        with patch.object(sys, "argv", ["claude-swap", "auto", "--help"]):
            with pytest.raises(SystemExit) as excinfo:
                cli.main()
        assert excinfo.value.code == 0
        out = capsys.readouterr().out
        assert "--once" in out
        assert "Exit codes" in out
        # Shared --threshold is 40-99.9; the per-window gates accept 1.0-99.9.
        assert "5h gate (1.0-99.9)" in out
        assert "Weekly (7d) gate (1.0-99.9)" in out

    def test_main_help_mentions_auto(self):
        result = subprocess.run(
            [sys.executable, "-m", "ccswap", "--help"],
            capture_output=True,
            text=True,
            env=_subprocess_env(),
        )
        assert "auto" in result.stdout

    def test_switcher_error_exits_1(self, temp_home, capsys):
        from ccswap.exceptions import ConfigError

        with patch("ccswap.cli.ClaudeAccountSwitcher",
                   side_effect=ConfigError("nope")), \
             patch.object(sys, "argv", ["claude-swap", "auto", "--once"]):
            with pytest.raises(SystemExit) as excinfo:
                cli.main()
        assert excinfo.value.code == 1
        assert "nope" in capsys.readouterr().err  # printer.error -> stderr


class TestAutoService:
    """`cswap auto --install-service` and friends drive launch_agent, not the engine."""

    @pytest.fixture
    def service(self, monkeypatch):
        seen = {"menubar_loaded": False}

        def _record(name, payload):
            def _call(*a, **k):
                seen["called"] = name
                seen["label"] = k.get("label")
                return payload

            return _call

        def _engine(*a, **k):
            raise AssertionError("a service flag must not start the engine")

        class _FakeSwitcher:
            def __init__(self, *a, **k):
                pass

            def _is_running_in_container(self):
                return False

        monkeypatch.setattr(cli, "ClaudeAccountSwitcher", _FakeSwitcher)
        monkeypatch.setattr(cli.os, "geteuid", lambda: 1000, raising=False)
        monkeypatch.setattr("ccswap.autoswitch.AutoSwitchEngine", _engine)
        monkeypatch.setattr(sys, "platform", "darwin")
        monkeypatch.setattr(
            "ccswap.launch_agent.is_loaded",
            lambda *a, **k: seen["menubar_loaded"],
        )
        monkeypatch.setattr(
            "ccswap.launch_agent.install",
            _record(
                "install",
                {
                    "label": "com.ccswap.auto",
                    "plist": "/tmp/auto.plist",
                    "program": ["/tmp/ccswap", "auto"],
                    "stdout_log": "/tmp/auto.log",
                    "stderr_log": "/tmp/auto.err",
                },
            ),
        )
        monkeypatch.setattr(
            "ccswap.launch_agent.uninstall",
            _record(
                "uninstall",
                {"label": "com.ccswap.auto", "was_loaded": True, "removed_plist": True},
            ),
        )
        monkeypatch.setattr(
            "ccswap.launch_agent.status",
            _record(
                "status",
                {
                    "label": "com.ccswap.auto",
                    "installed": True,
                    "loaded": True,
                    "state": "running",
                    "pid": 4242,
                    "plist": "/tmp/auto.plist",
                },
            ),
        )
        return seen

    def _run(self, monkeypatch, *argv):
        monkeypatch.setattr(sys, "argv", ["cswap", "auto", *argv])
        with pytest.raises(SystemExit) as exc:
            cli.main()
        return exc.value.code

    def test_install_targets_the_auto_label(self, monkeypatch, capsys, service):
        assert self._run(monkeypatch, "--install-service") == 0
        assert service["called"] == "install"
        assert service["label"] == "com.ccswap.auto"
        out = capsys.readouterr().out
        assert "installed" in out and "/tmp/auto.plist" in out

    def test_uninstall_targets_the_auto_label(self, monkeypatch, capsys, service):
        assert self._run(monkeypatch, "--uninstall-service") == 0
        assert service["called"] == "uninstall"
        assert service["label"] == "com.ccswap.auto"
        assert "removed" in capsys.readouterr().out

    def test_status_reports_state_and_pid(self, monkeypatch, capsys, service):
        assert self._run(monkeypatch, "--service-status") == 0
        assert service["called"] == "status"
        assert service["label"] == "com.ccswap.auto"
        out = capsys.readouterr().out
        assert "running" in out and "4242" in out

    def test_status_when_not_installed_names_the_auto_flag(
        self, monkeypatch, capsys, service
    ):
        monkeypatch.setattr(
            "ccswap.launch_agent.status",
            lambda *a, **k: {
                "label": "com.ccswap.auto",
                "installed": False,
                "loaded": False,
                "state": None,
                "pid": None,
                "plist": "/tmp/auto.plist",
            },
        )
        assert self._run(monkeypatch, "--service-status") == 0
        assert "ccswap auto --install-service" in capsys.readouterr().out

    def test_install_warns_when_the_menu_bar_service_is_also_loaded(
        self, monkeypatch, capsys, service
    ):
        service["menubar_loaded"] = True
        assert self._run(monkeypatch, "--install-service") == 0
        captured = capsys.readouterr()
        assert "menu bar" in (captured.out + captured.err).lower()

    def test_install_stays_quiet_without_the_menu_bar_service(
        self, monkeypatch, capsys, service
    ):
        assert self._run(monkeypatch, "--install-service") == 0
        captured = capsys.readouterr()
        assert "menu bar" not in (captured.out + captured.err).lower()

    def test_a_tuning_flag_alongside_a_service_flag_is_rejected(
        self, monkeypatch, capsys, service
    ):
        # The agent reads settings.json, so --threshold here would be dropped.
        assert self._run(monkeypatch, "--install-service", "--threshold", "80") == 2
        assert "called" not in service
        assert "ccswap config set" in capsys.readouterr().err

    def test_service_flags_together_are_rejected(self, monkeypatch, service):
        assert self._run(monkeypatch, "--install-service", "--service-status") == 2
        assert "called" not in service

    def test_refuses_to_install_as_root(self, monkeypatch, capsys, service):
        monkeypatch.setattr(cli.os, "geteuid", lambda: 0, raising=False)
        assert self._run(monkeypatch, "--install-service") == 1
        assert "called" not in service
        assert "root" in capsys.readouterr().err

    def test_refuses_off_macos(self, monkeypatch, capsys, service):
        from ccswap.exceptions import ClaudeSwitchError

        def _refuse(*a, **k):
            raise ClaudeSwitchError("only available on macOS")

        monkeypatch.setattr("ccswap.launch_agent.install", _refuse)
        assert self._run(monkeypatch, "--install-service") == 1
        assert "only available on macOS" in capsys.readouterr().err


class TestUnclaimedCommand:
    """Minor 2: the operator escape hatch for a stash row.

    ``--json`` emits bare entry ids, and the two conditions this branch
    introduces (a stranded row, a permanently unreadable one) both leave a row
    an operator must be able to see the slot/reason of, and drop.
    """

    def _stashed(self, temp_home):
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._init_sequence_file()
        entry_id = switcher._store._write_unclaimed_credential(
            "creds-bytes",
            {"reason": "consume-gate-persist-lock-failed",
             "configSlot": "2",
             "consumedFp": "fp-old"},
        )
        return switcher, entry_id

    def test_list_shows_slot_and_reason_not_just_the_id(self, temp_home, capsys):
        _, entry_id = self._stashed(temp_home)
        with patch("os.geteuid", return_value=1000, create=True):
            cli._unclaimed_command([])
        out = capsys.readouterr().out
        assert entry_id in out
        assert "consume-gate-persist-lock-failed" in out
        assert "2" in out

    def test_purge_removes_bytes_and_row(self, temp_home, capsys):
        switcher, entry_id = self._stashed(temp_home)
        with patch("os.geteuid", return_value=1000, create=True):
            cli._unclaimed_command(["--purge", entry_id])
        assert switcher.list_unclaimed_credentials() == {}
        assert not switcher._store._stash_entry_path(entry_id).exists()

    def test_purging_an_unknown_id_fails_loudly(self, temp_home):
        self._stashed(temp_home)
        with patch("os.geteuid", return_value=1000, create=True), \
             pytest.raises(SystemExit) as exc:
            cli._unclaimed_command(["--purge", "no-such-entry"])
        assert exc.value.code == 1

    def test_dispatched_from_main(self, temp_home):
        with patch("ccswap.cli._unclaimed_command") as fn, \
             patch.object(sys, "argv", ["claude-swap", "unclaimed", "--purge", "x"]):
            cli.main()
        fn.assert_called_once_with(["--purge", "x"])


class TestAutoSignals:
    """Ctrl-C and SIGTERM let `ccswap auto` finish a switch it has begun."""

    def test_ctrl_c_stops_the_engine_the_way_the_banner_promises(
        self, temp_home
    ):
        """The banner says "Ctrl-C to stop", so SIGINT must be handled.

        `KeyboardInterrupt` is a `BaseException`, so neither `except
        ClaudeSwitchError` nor `except Exception` in `tick()` catches it. Unhandled
        it propagates out of `_perform` between `switch_to` and the state write:
        the account IS switched, `lastSwitchAt` is not recorded, and the next
        engine sees no cooldown.

        Asserts the HANDLER is installed rather than simulating delivery;
        `stop()`'s own behaviour is covered on the engine side.
        """
        import signal as signal_mod

        installed = {}

        def record(sig, handler):
            installed[sig] = handler

        stopped = []

        class _Engine:
            dry_run = False

            def claim(self):
                pass

            def stop(self):
                stopped.append(True)

            def run_loop(self):
                return 0

        with patch.object(signal_mod, "signal", record), \
                patch("ccswap.autoswitch.AutoSwitchEngine",
                      return_value=_Engine()), \
                patch.object(sys, "argv", ["claude-swap", "auto"]):
            with pytest.raises(SystemExit):
                cli.main()

        assert signal_mod.SIGINT in installed, (
            f"handlers installed for {sorted(s.name for s in installed)}, the "
            "banner tells the user Ctrl-C stops it and nothing handles SIGINT"
        )
        installed[signal_mod.SIGINT]()
        installed[signal_mod.SIGTERM]()
        assert len(stopped) == 2, "a handler does not stop the engine"

    def test_a_second_ctrl_c_aborts_rather_than_doing_nothing(
        self, temp_home
    ):
        """One Ctrl-C asks; a second must be able to insist.

        `stop()` is idempotent, so a second call does nothing. The handler
        restores the default, so a second signal raises KeyboardInterrupt.
        """
        import signal as signal_mod

        installed = {}

        def record(sig, handler):
            installed[sig] = handler

        class _Engine:
            dry_run = False

            def claim(self):
                pass

            def stop(self):
                pass

            def run_loop(self):
                return 0

        with patch.object(signal_mod, "signal", record), \
                patch("ccswap.autoswitch.AutoSwitchEngine",
                      return_value=_Engine()), \
                patch.object(sys, "argv", ["claude-swap", "auto"]):
            with pytest.raises(SystemExit):
                cli.main()
            # Delivered INSIDE the patch, so the handler's own re-install is
            # recorded here instead of touching the test process's signals.
            installed[signal_mod.SIGINT]()

        assert installed[signal_mod.SIGINT] is signal_mod.default_int_handler, (
            "after the first Ctrl-C the handler is still the engine's stop(), "
            "which is a no-op the second time, so a second Ctrl-C cannot abort "
            "the check"
        )

    @pytest.mark.parametrize(
        "name, said", [("SIGINT", True), ("SIGTERM", False)], ids=["sigint", "sigterm"]
    )
    def test_only_ctrl_c_says_it_waits_for_the_check(self, capfd, name, said):
        import signal as signal_mod

        installed = {}
        with patch.object(signal_mod, "signal", installed.__setitem__):
            cli._arm_stop_signals(lambda: None)
            installed[getattr(signal_mod, name)]()
        out, err = capfd.readouterr()
        assert out == ""  # --json owns stdout
        assert ("Ctrl-C again quits now" in err) is said

    @pytest.mark.parametrize(
        "name, said", [("SIGINT", True), ("SIGTERM", False)], ids=["sigint", "sigterm"]
    )
    def test_one_signal_ends_the_loop_and_only_ctrl_c_says_so(
        self, temp_home, capsys, name, said
    ):
        import signal as signal_mod

        installed = {}

        class _Engine:
            dry_run = False

            def claim(self):
                pass

            def stop(self):
                pass

            def run_loop(self):
                installed[getattr(signal_mod, name)]()
                return 0

        with patch.object(signal_mod, "signal", installed.__setitem__), \
                patch("ccswap.autoswitch.AutoSwitchEngine",
                      return_value=_Engine()), \
                patch.object(sys, "argv", ["claude-swap", "auto"]):
            with pytest.raises(SystemExit) as excinfo:
                cli.main()

        assert excinfo.value.code == (130 if said else 0)  # launchd restarts on a non-zero exit
        assert ("Auto-switch stopped" in capsys.readouterr().out) == said

    def test_one_ctrl_c_under_json_keeps_stdout_json_lines(
        self, temp_home, capsys
    ):
        import signal as signal_mod

        from ccswap.autoswitch import ConfigWarningEvent

        installed = {}

        class _Engine:
            dry_run = False

            def claim(self):
                pass

            def __init__(self, switcher, settings, on_event, **kwargs):
                self.on_event = on_event

            def stop(self):
                pass

            def run_loop(self):
                self.on_event(ConfigWarningEvent(message="x"))
                installed[signal_mod.SIGINT]()
                return 0

        with patch.object(signal_mod, "signal", installed.__setitem__), \
                patch("ccswap.autoswitch.AutoSwitchEngine", _Engine), \
                patch.object(sys, "argv", ["claude-swap", "auto", "--json"]):
            with pytest.raises(SystemExit) as excinfo:
                cli.main()

        assert excinfo.value.code == 130
        out, err = capsys.readouterr()
        kinds = [json.loads(line)["event"] for line in out.splitlines()]
        assert kinds == ["config-warning"]
        assert "Auto-switch stopped" in err

    def test_one_ctrl_c_with_a_closed_stdout_pipe_exits_130(
        self, temp_home, monkeypatch
    ):
        import signal as signal_mod

        from ccswap.autoswitch import AutoSwitchEngine

        tick = AutoSwitchEngine.tick

        def interrupted_tick(engine):
            signal_mod.raise_signal(signal_mod.SIGINT)
            return tick(engine)

        # The real engine: its loop has to end with the reader gone as well.
        monkeypatch.setattr(AutoSwitchEngine, "tick", interrupted_tick)
        with _closed_pipe() as stdout:
            monkeypatch.setattr(sys, "stdout", stdout)
            with patch.object(sys, "argv", ["claude-swap", "auto"]):
                with pytest.raises(SystemExit) as excinfo:
                    cli.main()
            stdout.flush()  # Python does this again at exit

        assert excinfo.value.code == 130

    def test_once_is_interruptible_too(self, temp_home):
        """The handlers are installed before `--once` ticks.

        `--once` takes the same `_perform` path, so a Ctrl-C between
        `switch_to` and the state write would leave the account switched with
        no `lastSwitchAt`. Cron runs it, and a cron wrapper's timeout kills
        with SIGTERM.

        Asserts the handlers are in place WHEN THE TICK RUNS: installing them
        after the tick would satisfy a weaker assert and close nothing.
        """
        import signal as signal_mod

        installed = {}
        at_tick = {}

        def record(sig, handler):
            installed[sig] = handler

        class _Engine:
            dry_run = False

            def claim(self):
                pass

            def stop(self):
                pass

            def tick(self):
                at_tick.update(installed)
                from ccswap.autoswitch import TickOutcome

                return TickOutcome.NO_ACTION

        with patch.object(signal_mod, "signal", record), \
                patch("ccswap.autoswitch.AutoSwitchEngine",
                      return_value=_Engine()), \
                patch.object(sys, "argv", ["claude-swap", "auto", "--once"]):
            with pytest.raises(SystemExit):
                cli.main()

        missing = {signal_mod.SIGINT, signal_mod.SIGTERM} - set(at_tick)
        assert not missing, (
            f"`--once` ran its tick with {sorted(s.name for s in missing)} "
            "unhandled, a signal there leaves the account switched and "
            "lastSwitchAt unwritten"
        )

    @pytest.mark.parametrize(
        "name, code", [("SIGINT", 130), ("SIGTERM", 143)], ids=["sigint", "sigterm"]
    )
    def test_once_stopped_by_a_signal_does_not_exit_no_action(
        self, temp_home, monkeypatch, capsys, name, code
    ):
        import signal as signal_mod

        from ccswap.autoswitch import AutoSwitchEngine

        tick = AutoSwitchEngine.tick

        def signalled_tick(engine):
            signal_mod.raise_signal(getattr(signal_mod, name))
            return tick(engine)

        monkeypatch.setattr(AutoSwitchEngine, "tick", signalled_tick)
        with patch.object(sys, "argv", ["claude-swap", "auto", "--once", "--json"]):
            with pytest.raises(SystemExit) as excinfo:
                cli.main()

        assert json.loads(capsys.readouterr().out)["reason"] == "engine-stopped"
        assert excinfo.value.code == code

    @pytest.mark.parametrize(
        "flags, code", [(["--once"], 130), ([], 130)], ids=["once", "loop"]
    )
    def test_codex_auto_finishes_the_check_too(self, temp_home, monkeypatch, flags, code):
        import signal as signal_mod

        from ccswap.autoswitch import TickOutcome
        from ccswap.codex_autoswitch import CodexAutoSwitchEngine

        finished = []

        def signalled_tick(engine):
            signal_mod.raise_signal(signal_mod.SIGINT)
            finished.append(engine._stop.is_set())
            return TickOutcome.NO_ACTION

        monkeypatch.setattr(CodexAutoSwitchEngine, "tick", signalled_tick)
        monkeypatch.setattr(sys, "argv", ["ccswap", "codex", "auto", *flags])
        with pytest.raises(SystemExit) as excinfo:
            cli.main()
        assert excinfo.value.code == code
        assert finished == [True]

    def _about_to_switch(self, temp_home, monkeypatch):
        """A harness whose next `ccswap auto` check switches from 1 to 2, and a
        list whose sum moves ``time.monotonic`` forward."""
        clock = time.monotonic
        later = []
        monkeypatch.setattr(time, "monotonic", lambda: clock() + sum(later))
        harness = EngineHarness(temp_home)
        harness.seed(1, "a@example.com")
        harness.seed(2, "b@example.com")
        harness.make_live("a@example.com", 1)
        entries = {
            num: _entry_for(_usage(pct), time.time())
            for num, pct in (("1", 95), ("2", 5))
        }
        monkeypatch.setattr(
            harness.switcher, "usage_entries_by_account", lambda **_: entries
        )
        monkeypatch.setattr(cli, "ClaudeAccountSwitcher", lambda **_: harness.switcher)
        return harness, later

    @pytest.mark.parametrize(
        "names",
        [["SIGINT"], ["SIGTERM", "SIGTERM"]],
        ids=["sigint", "sigterm-twice"],
    )
    def test_once_signalled_during_the_switch_records_it_and_exits_0(
        self, temp_home, monkeypatch, names
    ):
        import signal as signal_mod

        harness, later = self._about_to_switch(temp_home, monkeypatch)
        switch_to = harness.switcher.switch_to

        def signalled_switch(*args, **kwargs):
            for name in names:
                signal_mod.raise_signal(getattr(signal_mod, name))
                later.append(5)
            return switch_to(*args, **kwargs)

        monkeypatch.setattr(harness.switcher, "switch_to", signalled_switch)
        with patch.object(sys, "argv", ["claude-swap", "auto", "--once", "--json"]):
            with pytest.raises(SystemExit) as excinfo:
                cli.main()

        assert excinfo.value.code == 0
        assert harness.state()["lastSwitchTo"] == "2"
        assert "lastSwitchAt" in harness.state()

    @pytest.mark.parametrize("flags", [["--once"], []], ids=["once", "loop"])
    def test_a_second_ctrl_c_aborts_the_check(self, temp_home, monkeypatch, capsys, flags):
        import signal as signal_mod

        harness, _later = self._about_to_switch(temp_home, monkeypatch)

        def stuck_switch(*args, **kwargs):
            signal_mod.raise_signal(signal_mod.SIGINT)
            signal_mod.raise_signal(signal_mod.SIGINT)

        monkeypatch.setattr(harness.switcher, "switch_to", stuck_switch)
        with patch.object(sys, "argv", ["claude-swap", "auto", "--json", *flags]):
            with pytest.raises(SystemExit) as excinfo:
                cli.main()

        assert excinfo.value.code == 130
        assert "Auto-switch stopped" in capsys.readouterr().err


class TestMapCommand:
    """`cswap map` / `cswap unmap` directory-mapping commands."""

    def _seeded_switcher_env(self, temp_home):
        """Build a real switcher with one managed account (slot 2)."""
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._init_sequence_file()
        data = switcher._get_sequence_data()
        data["accounts"]["2"] = {
            "email": "work@co.com",
            "uuid": "u2",
            "organizationUuid": "",
            "organizationName": "",
            "added": "2024-01-01T00:00:00Z",
        }
        data["sequence"] = [2]
        switcher._write_json(switcher.sequence_file, data)
        return switcher

    def test_map_account_to_path(self, temp_home, capsys):
        from ccswap.mappings import MappingStore
        self._seeded_switcher_env(temp_home)
        target = temp_home / "proj"
        target.mkdir()

        with patch("os.geteuid", return_value=1000, create=True):
            cli._map_command(["2", str(target)])

        store = MappingStore(ClaudeAccountSwitcher().backup_dir)
        entry = store.get(target)
        assert entry is not None
        assert entry["email"] == "work@co.com"
        assert "Mapped" in capsys.readouterr().out

    def test_map_nonexistent_path_warns_but_maps(self, temp_home, capsys):
        from ccswap.mappings import MappingStore
        self._seeded_switcher_env(temp_home)
        target = temp_home / "not-created-yet"

        with patch("os.geteuid", return_value=1000, create=True):
            cli._map_command(["2", str(target)])

        assert MappingStore(ClaudeAccountSwitcher().backup_dir).get(target) is not None
        assert "is not an existing directory" in capsys.readouterr().out

    def test_map_by_email_defaults_to_cwd(self, temp_home, monkeypatch, capsys):
        from ccswap.mappings import MappingStore
        self._seeded_switcher_env(temp_home)
        cwd = temp_home / "here"
        cwd.mkdir()
        monkeypatch.chdir(cwd)

        with patch("os.geteuid", return_value=1000, create=True):
            cli._map_command(["work@co.com"])

        store = MappingStore(ClaudeAccountSwitcher().backup_dir)
        assert store.get(cwd) is not None

    def test_map_comma_list_and_add_and_list(self, temp_home, capsys):
        from ccswap.mappings import MappingStore, entry_accounts
        switcher = self._seeded_switcher_env(temp_home)
        data = switcher._get_sequence_data()
        data["accounts"]["4"] = {
            "email": "home@co.com", "uuid": "u4", "organizationUuid": "",
            "organizationName": "", "added": "2024-01-01T00:00:00Z",
        }
        data["sequence"] = [2, 4]
        switcher._write_json(switcher.sequence_file, data)
        target = temp_home / "proj"
        target.mkdir()

        with patch("os.geteuid", return_value=1000, create=True):
            cli._map_command(["4,2", str(target)])
            cli._map_command(["--add", "2", str(target)])  # duplicate: no-op
            capsys.readouterr()
            cli._map_command([])

        entry = MappingStore(switcher.backup_dir).get(target)
        assert entry_accounts(entry) == [("home@co.com", ""), ("work@co.com", "")]
        out = capsys.readouterr().out
        assert out.index("4: home@co.com") < out.index("2: work@co.com")

    def test_map_unknown_account_errors(self, temp_home, capsys):
        self._seeded_switcher_env(temp_home)
        with patch("os.geteuid", return_value=1000, create=True):
            with pytest.raises(SystemExit) as exc:
                cli._map_command(["999", str(temp_home)])
        assert exc.value.code == 1
        assert "Error" in capsys.readouterr().err

    def test_map_list_empty(self, temp_home, capsys):
        self._seeded_switcher_env(temp_home)
        with patch("os.geteuid", return_value=1000, create=True):
            cli._map_command([])
        assert "No directory mappings yet" in capsys.readouterr().out

    def test_map_list_shows_entries(self, temp_home, capsys):
        from ccswap.mappings import MappingStore
        switcher = self._seeded_switcher_env(temp_home)
        target = temp_home / "proj"
        target.mkdir()
        MappingStore(switcher.backup_dir).set(target, "work@co.com", "")

        with patch("os.geteuid", return_value=1000, create=True):
            cli._map_command([])

        out = capsys.readouterr().out
        assert "Directory mappings" in out
        assert "work@co.com" in out
        assert "2:" in out  # slot number resolved
        assert "[personal]" not in out  # sole holder of its email: ``auto`` hides the tag

    @pytest.mark.parametrize("mode, tagged", [("auto", True), ("off", False)])
    def test_map_list_org_tag_follows_ui_org_tag(self, temp_home, capsys, mode, tagged):
        from ccswap.mappings import MappingStore
        from ccswap.settings import settings_path
        switcher = self._seeded_switcher_env(temp_home)
        data = switcher._get_sequence_data()
        data["accounts"]["3"] = {
            **data["accounts"]["2"], "organizationUuid": "org-3", "organizationName": "orgB",
        }
        data["sequence"] = [2, 3]
        switcher._write_json(switcher.sequence_file, data)
        settings_path(switcher.backup_dir).write_text(json.dumps({"ui": {"orgTag": mode}}))
        target = temp_home / "proj"
        target.mkdir()
        MappingStore(switcher.backup_dir).set(target, "work@co.com", "")

        with patch("os.geteuid", return_value=1000, create=True):
            cli._map_command([])

        assert ("[personal]" in capsys.readouterr().out) is tagged

    def test_map_list_flags_removed_account(self, temp_home, capsys):
        from ccswap.mappings import MappingStore
        switcher = self._seeded_switcher_env(temp_home)
        target = temp_home / "proj"
        target.mkdir()
        # Map an account identity that is not in the sequence.
        MappingStore(switcher.backup_dir).set(target, "ghost@co.com", "")

        with patch("os.geteuid", return_value=1000, create=True):
            cli._map_command([])

        assert "account removed" in capsys.readouterr().out

    def test_unmap_removes(self, temp_home, capsys):
        from ccswap.mappings import MappingStore
        switcher = self._seeded_switcher_env(temp_home)
        target = temp_home / "proj"
        target.mkdir()
        store = MappingStore(switcher.backup_dir)
        store.set(target, "work@co.com", "")

        with patch("os.geteuid", return_value=1000, create=True):
            cli._unmap_command([str(target)])

        assert store.get(target) is None
        assert "Unmapped" in capsys.readouterr().out

    def test_unmap_nonexistent_notes(self, temp_home, capsys):
        self._seeded_switcher_env(temp_home)
        target = temp_home / "proj"
        target.mkdir()
        with patch("os.geteuid", return_value=1000, create=True):
            cli._unmap_command([str(target)])
        assert "No mapping for" in capsys.readouterr().out

    def test_map_dispatched_from_main(self, temp_home):
        """`cswap map` routes through main() to _map_command."""
        with patch("ccswap.cli._map_command") as map_fn, \
             patch.object(sys, "argv", ["claude-swap", "map", "2", "/tmp/x"]):
            cli.main()
        map_fn.assert_called_once_with(["2", "/tmp/x"])

    def test_unmap_dispatched_from_main(self, temp_home):
        with patch("ccswap.cli._unmap_command") as unmap_fn, \
             patch.object(sys, "argv", ["claude-swap", "unmap", "/tmp/x"]):
            cli.main()
        unmap_fn.assert_called_once_with(["/tmp/x"])

    @pytest.mark.skipif(sys.platform == "win32", reason="root guard is POSIX-only")
    def test_unmap_refuses_root(self, temp_home, capsys):
        self._seeded_switcher_env(temp_home)
        with patch("os.geteuid", return_value=0, create=True), \
             patch.object(ClaudeAccountSwitcher, "_is_running_in_container", return_value=False):
            with pytest.raises(SystemExit) as exc:
                cli._unmap_command([str(temp_home)])
        assert exc.value.code == 1
        assert "root" in capsys.readouterr().err

    @pytest.mark.skipif(sys.platform == "win32", reason="root guard is POSIX-only")
    def test_map_refuses_root(self, temp_home, capsys):
        self._seeded_switcher_env(temp_home)
        with patch("os.geteuid", return_value=0, create=True), \
             patch.object(ClaudeAccountSwitcher, "_is_running_in_container", return_value=False):
            with pytest.raises(SystemExit) as exc:
                cli._map_command(["2", str(temp_home)])
        assert exc.value.code == 1
        assert "root" in capsys.readouterr().err


class TestAliasCommand:
    """`cswap alias` — set/unset/list a short display alias for an account."""

    def _seeded_switcher_env(self, temp_home):
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._init_sequence_file()
        data = switcher._get_sequence_data()
        data["accounts"]["2"] = {
            "email": "work@co.com",
            "uuid": "u2",
            "organizationUuid": "",
            "organizationName": "",
            "added": "2024-01-01T00:00:00Z",
        }
        data["sequence"] = [2]
        switcher._write_json(switcher.sequence_file, data)
        return switcher

    def test_set_alias_by_number(self, temp_home, capsys):
        self._seeded_switcher_env(temp_home)
        with patch("os.geteuid", return_value=1000, create=True):
            cli._alias_command(["2", "dev"])

        data = ClaudeAccountSwitcher()._get_sequence_data()
        assert data["accounts"]["2"]["alias"] == "dev"
        assert "dev" in capsys.readouterr().out

    def test_set_alias_by_email(self, temp_home, capsys):
        self._seeded_switcher_env(temp_home)
        with patch("os.geteuid", return_value=1000, create=True):
            cli._alias_command(["work@co.com", "dev"])

        data = ClaudeAccountSwitcher()._get_sequence_data()
        assert data["accounts"]["2"]["alias"] == "dev"

    def test_unset_alias(self, temp_home, capsys):
        switcher = self._seeded_switcher_env(temp_home)
        data = switcher._get_sequence_data()
        data["accounts"]["2"]["alias"] = "dev"
        switcher._write_json(switcher.sequence_file, data)

        with patch("os.geteuid", return_value=1000, create=True):
            cli._alias_command(["2", "--unset"])

        data = ClaudeAccountSwitcher()._get_sequence_data()
        assert "alias" not in data["accounts"]["2"]

    def test_list_aliases(self, temp_home, capsys):
        switcher = self._seeded_switcher_env(temp_home)
        data = switcher._get_sequence_data()
        data["accounts"]["2"]["alias"] = "dev"
        switcher._write_json(switcher.sequence_file, data)

        with patch("os.geteuid", return_value=1000, create=True):
            cli._alias_command([])

        out = capsys.readouterr().out
        assert "dev" in out

    def test_missing_name_errors(self, temp_home, capsys):
        self._seeded_switcher_env(temp_home)
        with patch("os.geteuid", return_value=1000, create=True):
            with pytest.raises(SystemExit):
                cli._alias_command(["2"])

    def test_unset_without_account_errors(self, temp_home, capsys):
        """`cswap alias --unset` with no target must error, not silently list."""
        self._seeded_switcher_env(temp_home)
        with patch("os.geteuid", return_value=1000, create=True):
            with pytest.raises(SystemExit):
                cli._alias_command(["--unset"])

    def test_unset_with_name_errors(self, temp_home, capsys):
        self._seeded_switcher_env(temp_home)
        with patch("os.geteuid", return_value=1000, create=True):
            with pytest.raises(SystemExit):
                cli._alias_command(["2", "dev", "--unset"])

    def test_invalid_alias_errors(self, temp_home, capsys):
        self._seeded_switcher_env(temp_home)
        with patch("os.geteuid", return_value=1000, create=True):
            with pytest.raises(SystemExit) as exc:
                cli._alias_command(["2", "123"])
        assert exc.value.code == 1
        assert "Error" in capsys.readouterr().err

    def test_unknown_account_errors(self, temp_home, capsys):
        self._seeded_switcher_env(temp_home)
        with patch("os.geteuid", return_value=1000, create=True):
            with pytest.raises(SystemExit) as exc:
                cli._alias_command(["999", "dev"])
        assert exc.value.code == 1

    def test_dispatched_from_main(self, temp_home):
        with patch("ccswap.cli._alias_command") as alias_fn, \
             patch.object(sys, "argv", ["claude-swap", "alias", "2", "dev"]):
            cli.main()
        alias_fn.assert_called_once_with(["2", "dev"])

    @pytest.mark.skipif(sys.platform == "win32", reason="root guard is POSIX-only")
    def test_alias_refuses_root(self, temp_home, capsys):
        self._seeded_switcher_env(temp_home)
        with patch("os.geteuid", return_value=0, create=True), \
             patch.object(ClaudeAccountSwitcher, "_is_running_in_container", return_value=False):
            with pytest.raises(SystemExit) as exc:
                cli._alias_command(["2", "dev"])
        assert exc.value.code == 1
        assert "root" in capsys.readouterr().err

    def test_add_with_alias_flag(self, temp_home, mock_claude_config, capsys):
        fake_creds = json.dumps({"claudeAiOauth": {"accessToken": "tok"}})
        with patch("os.geteuid", return_value=1000, create=True), \
             patch.object(ClaudeAccountSwitcher, "_read_active_credentials",
                          return_value=ActiveCredentials(fake_creds, False)), \
             patch.object(ClaudeAccountSwitcher, "_write_account_credentials"), \
             patch.object(sys, "argv", ["claude-swap", "add", "--alias", "dev"]):
            cli.main()

        data = ClaudeAccountSwitcher()._get_sequence_data()
        assert data["accounts"]["1"]["alias"] == "dev"

    def test_alias_flag_without_add_errors(self, temp_home, capsys):
        with patch("os.geteuid", return_value=1000, create=True), \
             patch.object(sys, "argv", ["claude-swap", "list", "--alias", "dev"]):
            with pytest.raises(SystemExit) as exc:
                cli.main()
        assert exc.value.code == 2
        assert "--alias can only be used with 'add'" in capsys.readouterr().err


class TestRunAutoResolve:
    """`cswap run` with no account resolves the cwd's directory mapping."""

    def _fake_manager(self, calls, identities=None):
        identities = [] if identities is None else identities

        class FakeSessionManager:
            def __init__(self, switcher):
                pass

            def run(
                self,
                identifier,
                claude_args,
                share=True,
                share_history=None,
                require_session=False,
                *, quiet=False,
                expected_identity=None,
            ):
                calls.append(("run", identifier, claude_args, share, share_history))
                identities.append(expected_identity)

            def exec_default(self, claude_args):
                calls.append(("exec_default", claude_args))

        return FakeSessionManager

    def _fake_switcher(self, backup, seq):
        sw = MagicMock()
        sw.backup_dir = backup
        sw.lock_file = backup / ".lock"  # run() takes it before the exec
        sw._get_sequence_data_migrated.return_value = seq
        # Use the real resolvers, not MagicMock auto-attrs.
        sw._find_account_slot = ClaudeAccountSwitcher._find_account_slot
        sw.account_for_directory = (
            lambda d: ClaudeAccountSwitcher.account_for_directory(sw, d)
        )
        return sw

    def test_mapped_dir_runs_resolved_account(self, tmp_path, monkeypatch):
        from ccswap.mappings import MappingStore

        repo = tmp_path / "work" / "client-app"
        repo.mkdir(parents=True)
        backup = tmp_path / "backup"
        backup.mkdir()
        MappingStore(backup).set(repo, "work@co.com", "org-1")
        seq = {
            "accounts": {
                "2": {
                    "email": "work@co.com",
                    "organizationUuid": "org-1",
                    "organizationName": "Co",
                }
            },
            "sequence": [2],
        }
        calls, identities = [], []
        monkeypatch.chdir(repo)
        with patch("ccswap.session.SessionManager",
                   self._fake_manager(calls, identities)), \
             patch("ccswap.cli.ClaudeAccountSwitcher",
                   return_value=self._fake_switcher(backup, seq)), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch.object(sys, "argv", ["claude-swap", "run"]):
            cli.main()
        assert ("run", "2", [], True, None) in calls
        # The mapping's identity goes along, so a renumbered slot is refused.
        assert identities == [("work@co.com", "org-1")]

    def test_mapped_subdir_inherits(self, tmp_path, monkeypatch):
        from ccswap.mappings import MappingStore

        repo = tmp_path / "work"
        sub = repo / "client" / "src"
        sub.mkdir(parents=True)
        backup = tmp_path / "backup"
        backup.mkdir()
        MappingStore(backup).set(repo, "work@co.com", "")
        seq = {
            "accounts": {"2": {"email": "work@co.com", "organizationUuid": "",
                                "organizationName": ""}},
            "sequence": [2],
        }
        calls = []
        monkeypatch.chdir(sub)
        with patch("ccswap.session.SessionManager", self._fake_manager(calls)), \
             patch("ccswap.cli.ClaudeAccountSwitcher",
                   return_value=self._fake_switcher(backup, seq)), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch.object(sys, "argv", ["claude-swap", "run"]):
            cli.main()
        assert ("run", "2", [], True, None) in calls

    def test_unmapped_dir_falls_back_to_default(self, tmp_path, monkeypatch, capsys):
        backup = tmp_path / "backup"
        backup.mkdir()
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        calls = []
        monkeypatch.chdir(scratch)
        with patch("ccswap.session.SessionManager", self._fake_manager(calls)), \
             patch("ccswap.cli.ClaudeAccountSwitcher",
                   return_value=self._fake_switcher(backup, {"accounts": {}, "sequence": []})), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch.object(sys, "argv", ["claude-swap", "run"]):
            cli.main()
        assert ("exec_default", []) in calls
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "No account mapped" in captured.err

    def _auto_pick_run(
        self, tmp_path, monkeypatch, *, setting, mapped, picked, extra=(), pick_error=None
    ):
        from ccswap.mappings import MappingStore
        from ccswap.settings import set_setting

        repo = tmp_path / "repo"
        repo.mkdir()
        backup = tmp_path / "backup"
        backup.mkdir()
        set_setting(backup, "run.autoPick", "true" if setting else "false")
        seq = {"accounts": {}, "sequence": []}
        if mapped:
            MappingStore(backup).set(repo, "work@co.com", "")
            seq = {
                "accounts": {"2": {"email": "work@co.com", "organizationUuid": "",
                                    "organizationName": ""}},
                "sequence": [2],
            }
        calls = []
        monkeypatch.chdir(repo)
        with patch("ccswap.session.SessionManager", self._fake_manager(calls)), \
             patch("ccswap.session.auto_pick_slot", return_value=picked,
                   side_effect=pick_error) as pick, \
             patch("ccswap.cli.ClaudeAccountSwitcher",
                   return_value=self._fake_switcher(backup, seq)), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch.object(sys, "argv", ["claude-swap", "run", *extra]):
            cli.main()
        return calls, pick

    def test_auto_pick_launches_picked_account(self, tmp_path, monkeypatch, capsys):
        calls, _ = self._auto_pick_run(
            tmp_path, monkeypatch, setting=True, mapped=False,
            picked=("3", "x@y.com", 1, 31.0),
        )
        assert ("run", "3", [], True, None) in calls
        assert "picked account 3 (x@y.com), 1 live session, 31%\n" in capsys.readouterr().err

    def test_auto_pick_nothing_eligible_launches_default(self, tmp_path, monkeypatch, capsys):
        calls, _ = self._auto_pick_run(
            tmp_path, monkeypatch, setting=True, mapped=False, picked=None,
        )
        assert ("exec_default", []) in calls
        assert "no account has room" in capsys.readouterr().err

    @pytest.mark.parametrize("picked,pick_error", [(None, None), (None, RuntimeError("boom"))])
    def test_auto_pick_require_session_refuses_the_default_fallback(
        self, tmp_path, monkeypatch, capsys, picked, pick_error
    ):
        with pytest.raises(SystemExit) as exc:
            self._auto_pick_run(
                tmp_path, monkeypatch, setting=True, mapped=False, picked=picked,
                extra=["--require-session"], pick_error=pick_error,
            )
        assert exc.value.code == 1
        assert "--require-session" in capsys.readouterr().err

    def test_auto_pick_off_is_unchanged(self, tmp_path, monkeypatch, capsys):
        calls, pick = self._auto_pick_run(
            tmp_path, monkeypatch, setting=False, mapped=False,
            picked=("3", "x@y.com", 0, 31.0),
        )
        assert ("exec_default", []) in calls
        pick.assert_not_called()
        assert "No account mapped" in capsys.readouterr().err

    def test_auto_pick_failure_falls_back_to_default(self, tmp_path, monkeypatch, capsys):
        from ccswap.settings import set_setting

        backup = tmp_path / "backup"
        backup.mkdir()
        set_setting(backup, "run.autoPick", "true")
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        calls = []
        monkeypatch.chdir(scratch)
        with patch("ccswap.session.SessionManager", self._fake_manager(calls)), \
             patch("ccswap.session.auto_pick_slot", side_effect=RuntimeError("boom")), \
             patch("ccswap.cli.ClaudeAccountSwitcher",
                   return_value=self._fake_switcher(backup, {"accounts": {}, "sequence": []})), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch.object(sys, "argv", ["claude-swap", "run"]):
            cli.main()
        assert ("exec_default", []) in calls
        assert "could not pick an account" in capsys.readouterr().err

    def test_mapping_wins_over_auto_pick(self, tmp_path, monkeypatch):
        calls, pick = self._auto_pick_run(
            tmp_path, monkeypatch, setting=True, mapped=True,
            picked=("3", "x@y.com", 0, 31.0),
        )
        assert ("run", "2", [], True, None) in calls
        pick.assert_not_called()

    def test_explicit_auto_pick_flag_bypasses_mapping_and_quiet_silences_stderr(
        self, tmp_path, monkeypatch, capsys
    ):
        calls, pick = self._auto_pick_run(
            tmp_path, monkeypatch, setting=False, mapped=True,
            picked=("3", "x@y.com", 0, 31.0),
            extra=["--auto-pick", "--quiet"],
        )
        assert ("run", "3", [], True, None) in calls
        pick.assert_called_once()
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == ""

    def test_fail_closed_exits_3_when_no_account_has_room(
        self, tmp_path, monkeypatch, capsys
    ):
        with pytest.raises(SystemExit) as exc:
            self._auto_pick_run(
                tmp_path, monkeypatch, setting=False, mapped=False,
                picked=None, extra=["--auto-pick", "--fail-closed", "--quiet"],
            )
        assert exc.value.code == 3
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "--fail-closed" in captured.err

    def test_fail_closed_exit_3_includes_account_block_detail(
        self, tmp_path, monkeypatch, capsys
    ):
        with patch(
            "ccswap.session.describe_fail_closed_block",
            return_value="Account-1 (a@x.com): 7d 96%, resets 2026-12-29T01:00:00Z; Account-2 (b@x.com): no credentials (run 'ccswap relogin 2')",
        ):
            with pytest.raises(SystemExit) as exc:
                self._auto_pick_run(
                    tmp_path, monkeypatch, setting=False, mapped=False,
                    picked=None, extra=["--auto-pick", "--fail-closed", "--quiet"],
                )
        assert exc.value.code == 3
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "--fail-closed" in captured.err
        assert "7d 96%" in captured.err
        assert "ccswap relogin 2" in captured.err

    def test_fail_closed_implies_auto_pick_in_unmapped_dir(
        self, tmp_path, monkeypatch, capsys
    ):
        # run.autoPick off and no --auto-pick: --fail-closed must still pick an
        # account when one has room and exit 3 when none does, never exec_default.
        has_room = tmp_path / "has-room"
        has_room.mkdir()
        calls, pick = self._auto_pick_run(
            has_room, monkeypatch, setting=False, mapped=False,
            picked=("3", "x@y.com", 0, 31.0), extra=["--fail-closed"],
        )
        assert ("run", "3", [], True, None) in calls
        assert not any(c[0] == "exec_default" for c in calls)
        pick.assert_called_once()
        assert pick.call_args.kwargs["fail_closed"] is True
        capsys.readouterr()

        no_room = tmp_path / "no-room"
        no_room.mkdir()
        with pytest.raises(SystemExit) as exc:
            self._auto_pick_run(
                no_room, monkeypatch, setting=False, mapped=False,
                picked=None, extra=["--fail-closed"],
            )
        assert exc.value.code == 3
        assert "--fail-closed" in capsys.readouterr().err

    def test_run_fail_closed_setting_implies_auto_pick_in_unmapped_dir(
        self, tmp_path, monkeypatch, capsys
    ):
        from ccswap.settings import set_setting

        repo = tmp_path / "repo"
        repo.mkdir()
        backup = tmp_path / "backup"
        backup.mkdir()
        set_setting(backup, "run.failClosed", "true")
        calls = []
        monkeypatch.chdir(repo)
        with patch("ccswap.session.SessionManager", self._fake_manager(calls)), \
             patch("ccswap.session.auto_pick_slot", return_value=None) as pick, \
             patch("ccswap.cli.ClaudeAccountSwitcher",
                   return_value=self._fake_switcher(backup, {"accounts": {}, "sequence": []})), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch.object(sys, "argv", ["claude-swap", "run"]):
            with pytest.raises(SystemExit) as exc:
                cli.main()
        assert exc.value.code == 3
        pick.assert_called_once()
        assert not any(c[0] == "exec_default" for c in calls)
        assert "--fail-closed" in capsys.readouterr().err

    @pytest.mark.parametrize("picked,pick_error", [(None, None), (None, RuntimeError("boom"))])
    def test_fail_closed_and_require_session_exits_3(
        self, tmp_path, monkeypatch, capsys, picked, pick_error
    ):
        with pytest.raises(SystemExit) as exc:
            self._auto_pick_run(
                tmp_path, monkeypatch, setting=False, mapped=False,
                picked=picked, pick_error=pick_error,
                extra=["--fail-closed", "--require-session"],
            )
        assert exc.value.code == 3
        assert "--fail-closed" in capsys.readouterr().err

    def test_quiet_suppresses_real_session_manager_run_notices_but_keeps_warnings(
        self, tmp_path, monkeypatch, capsys
    ):
        from ccswap import session as session_mod

        class _ExecCalled(Exception):
            def __init__(self, claude_bin, claude_args, env):
                self.claude_bin = claude_bin
                self.claude_args = claude_args
                self.env = env

        repo = tmp_path / "repo"
        repo.mkdir()
        backup = tmp_path / "backup"
        backup.mkdir()
        seq = {
            "accounts": {
                "1": {"email": "active@x.com", "organizationUuid": "org-1", "organizationName": ""},
                "2": {"email": "other@x.com", "organizationUuid": "org-2", "organizationName": ""},
            },
            "sequence": [1, 2],
        }
        sw = self._fake_switcher(backup, seq)
        sw.resolve_account.side_effect = lambda ident: (
            ("1", "active@x.com", "org-1") if ident == "1" else ("2", "other@x.com", "org-2")
        )
        sw._account_kind.return_value = "oauth"
        sw._get_current_account.return_value = ("active@x.com", "org-1")
        # The default login is the account the config names.
        sw.live_login_account.side_effect = lambda labelled: labelled

        def fake_exec(self, claude_bin, claude_args, env):
            raise _ExecCalled(claude_bin, claude_args, env)

        monkeypatch.chdir(repo)
        monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
        monkeypatch.setattr(session_mod.shutil, "which", lambda name: "/usr/local/bin/claude")
        monkeypatch.setattr(session_mod.SessionManager, "_exec", fake_exec)
        monkeypatch.setattr(
            session_mod.SessionManager, "_default_login_signed_out", lambda self: False
        )
        monkeypatch.setattr(
            session_mod.SessionManager, "setup_session",
            lambda self, ident, share, share_history=None, quiet=False, expected_identity=None: (
                backup / "sessions" / "2", "2", "other@x.com"
            ),
        )

        # Direct-launch fast path (active account): --quiet suppresses the direct-launch notice.
        with patch("ccswap.cli.ClaudeAccountSwitcher", return_value=sw), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch.object(sys, "argv", ["claude-swap", "run", "1", "--quiet"]):
            with pytest.raises(_ExecCalled) as exc:
                cli.main()
        assert "CLAUDE_CONFIG_DIR" not in exc.value.env
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == ""

        # Direct-launch without --quiet prints the direct-launch notice on stderr.
        with patch("ccswap.cli.ClaudeAccountSwitcher", return_value=sw), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch.object(sys, "argv", ["claude-swap", "run", "1"]):
            with pytest.raises(_ExecCalled):
                cli.main()
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "launching claude directly" in captured.err

        # Session-mode path (non-active account): --quiet suppresses the launch banner.
        with patch("ccswap.cli.ClaudeAccountSwitcher", return_value=sw), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch.object(sys, "argv", ["claude-swap", "run", "2", "--quiet"]):
            with pytest.raises(_ExecCalled) as exc:
                cli.main()
        assert exc.value.env["CLAUDE_CONFIG_DIR"] == str(backup / "sessions" / "2")
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == ""

        # Auto-pick path with --quiet: suppresses both the picked line and real SessionManager banner.
        with patch("ccswap.cli.ClaudeAccountSwitcher", return_value=sw), \
             patch("ccswap.session.auto_pick_slot", return_value=("2", "other@x.com", 0, 25.0)), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch.object(sys, "argv", ["claude-swap", "run", "--auto-pick", "--quiet"]):
            with pytest.raises(_ExecCalled):
                cli.main()
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == ""

        # Session-mode without --quiet prints the launch banner on stderr.
        with patch("ccswap.cli.ClaudeAccountSwitcher", return_value=sw), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch.object(sys, "argv", ["claude-swap", "run", "2"]):
            with pytest.raises(_ExecCalled):
                cli.main()
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Launching" in captured.err
        assert "[session mode]" in captured.err

        # Warnings still print even with --quiet (e.g., CLAUDE_CONFIG_DIR override warning).
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "preset"))
        monkeypatch.setattr(
            session_mod.SessionManager, "_default_login_identity",
            staticmethod(lambda: ("active@x.com", "org-1")),
        )
        with patch("ccswap.cli.ClaudeAccountSwitcher", return_value=sw), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch.object(sys, "argv", ["claude-swap", "run", "2", "--quiet"]):
            with pytest.raises(_ExecCalled):
                cli.main()
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "CLAUDE_CONFIG_DIR is already set" in captured.err
        assert "Launching" not in captured.err

    def test_quiet_keeps_removed_mapped_account_warning(self, tmp_path, monkeypatch, capsys):
        from ccswap.mappings import MappingStore

        repo = tmp_path / "repo"
        repo.mkdir()
        backup = tmp_path / "backup"
        backup.mkdir()
        MappingStore(backup).set(repo, "ghost@co.com", "")
        calls = []
        monkeypatch.chdir(repo)
        with patch("ccswap.session.SessionManager", self._fake_manager(calls)), \
             patch("ccswap.cli.ClaudeAccountSwitcher",
                   return_value=self._fake_switcher(backup, {"accounts": {}, "sequence": []})), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch.object(sys, "argv", ["claude-swap", "run", "--quiet"]):
            cli.main()
        assert ("exec_default", []) in calls
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "ghost@co.com" in captured.err

    def test_quiet_help_mentions_warnings_and_errors_still_print(self, capsys):
        with patch("os.geteuid", return_value=1000, create=True), \
             patch.object(sys, "argv", ["claude-swap", "run", "--help"]):
            with pytest.raises(SystemExit) as exc:
                cli.main()
        assert exc.value.code == 0
        out = " ".join(capsys.readouterr().out.split())
        assert "Hide informational notices" in out
        assert "warnings and errors still print" in out

    def test_fail_closed_busy_lease_lock_still_launches_picked_account(
        self, tmp_path, monkeypatch, capsys
    ):
        from ccswap import session as session_mod
        from ccswap.exceptions import LockError

        repo = tmp_path / "repo"
        repo.mkdir()
        backup = tmp_path / "backup"
        backup.mkdir()
        sw = self._fake_switcher(backup, {"accounts": {}, "sequence": []})
        sw.switchable_account_numbers.return_value = ["1", "2"]
        sw.account_kind_for.return_value = "oauth"
        sw.account_identity.side_effect = lambda n: {"email": f"{n}@x.com"}
        sw.live_session_starts_for.return_value = []
        sw._get_sequence_data_migrated.return_value = {}
        sw._find_account_slot.return_value = None
        sw.usage_entries_by_account.return_value = {
            "1": MagicMock(decision_value=lambda: {"five_hour": {"pct": 95.0}}, last_good=None),
            "2": MagicMock(decision_value=lambda: {"five_hour": {"pct": 30.0}}, last_good=None),
        }

        class BusyLock:
            def __init__(self, path, timeout=10.0):
                pass

            def __enter__(self):
                raise LockError("Failed to acquire lock - another instance may be running")

            def __exit__(self, *args):
                return False

        calls = []
        fake_mgr = self._fake_manager(calls)
        fake_mgr._default_login_identity = staticmethod(lambda: None)
        monkeypatch.chdir(repo)
        monkeypatch.setattr(session_mod, "FileLock", BusyLock)
        monkeypatch.setattr(session_mod, "list_sessions", lambda d=None: [])
        with patch("ccswap.session.SessionManager", fake_mgr), \
             patch("ccswap.cli.ClaudeAccountSwitcher", return_value=sw), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch.object(
                 sys, "argv", ["claude-swap", "run", "--auto-pick", "--fail-closed", "--quiet"]
             ):
            cli.main()
        assert ("run", "2", [], True, None) in calls
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == ""

    def test_fail_closed_passes_through_version_probe_without_picking(
        self, tmp_path, monkeypatch, capsys
    ):
        calls, pick = self._auto_pick_run(
            tmp_path, monkeypatch, setting=True, mapped=False,
            picked=None, extra=["--auto-pick", "--fail-closed", "--quiet", "--", "--version"],
        )
        assert ("exec_default", ["--version"]) in calls
        pick.assert_not_called()

    def test_removed_account_falls_back_with_warning(self, tmp_path, monkeypatch, capsys):
        from ccswap.mappings import MappingStore

        repo = tmp_path / "repo"
        repo.mkdir()
        backup = tmp_path / "backup"
        backup.mkdir()
        MappingStore(backup).set(repo, "ghost@co.com", "")
        calls = []
        monkeypatch.chdir(repo)
        with patch("ccswap.session.SessionManager", self._fake_manager(calls)), \
             patch("ccswap.cli.ClaudeAccountSwitcher",
                   return_value=self._fake_switcher(backup, {"accounts": {}, "sequence": []})), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch.object(sys, "argv", ["claude-swap", "run"]):
            cli.main()
        assert ("exec_default", []) in calls
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "no longer exists" in captured.err

    def test_explicit_account_still_runs(self, tmp_path, monkeypatch):
        """An explicit account argument bypasses mapping resolution."""
        backup = tmp_path / "backup"
        backup.mkdir()
        calls = []
        monkeypatch.chdir(tmp_path)
        with patch("ccswap.session.SessionManager", self._fake_manager(calls)), \
             patch("ccswap.cli.ClaudeAccountSwitcher",
                   return_value=self._fake_switcher(backup, {"accounts": {}, "sequence": []})), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch.object(sys, "argv", ["claude-swap", "run", "3"]):
            cli.main()
        assert ("run", "3", [], True, None) in calls

    def test_no_account_forwards_tail(self, tmp_path, monkeypatch):
        from ccswap.mappings import MappingStore

        repo = tmp_path / "repo"
        repo.mkdir()
        backup = tmp_path / "backup"
        backup.mkdir()
        MappingStore(backup).set(repo, "work@co.com", "")
        seq = {
            "accounts": {"2": {"email": "work@co.com", "organizationUuid": "",
                                "organizationName": ""}},
            "sequence": [2],
        }
        calls = []
        monkeypatch.chdir(repo)
        with patch("ccswap.session.SessionManager", self._fake_manager(calls)), \
             patch("ccswap.cli.ClaudeAccountSwitcher",
                   return_value=self._fake_switcher(backup, seq)), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch.object(sys, "argv", ["claude-swap", "run", "--", "--resume"]):
            cli.main()
        assert ("run", "2", ["--resume"], True, None) in calls

    def test_no_account_forwards_share_history(self, tmp_path, monkeypatch):
        """--share-history survives the mapped-account resolution path."""
        from ccswap.mappings import MappingStore

        repo = tmp_path / "repo"
        repo.mkdir()
        backup = tmp_path / "backup"
        backup.mkdir()
        MappingStore(backup).set(repo, "work@co.com", "")
        seq = {
            "accounts": {"2": {"email": "work@co.com", "organizationUuid": "",
                                "organizationName": ""}},
            "sequence": [2],
        }
        calls = []
        monkeypatch.chdir(repo)
        with patch("ccswap.session.SessionManager", self._fake_manager(calls)), \
             patch("ccswap.cli.ClaudeAccountSwitcher",
                   return_value=self._fake_switcher(backup, seq)), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch.object(sys, "argv", ["claude-swap", "run", "--share-history"]):
            cli.main()
        assert ("run", "2", [], True, True) in calls


class TestDisableEnableDispatch:
    """`cswap disable`/`cswap enable` (and the legacy --disable-account /
    --enable-account flags) forward to switcher.set_account_disabled."""

    def _run(self, argv):
        with patch("ccswap.cli.ClaudeAccountSwitcher") as switcher_cls, \
             patch.object(sys, "argv", ["claude-swap", *argv]), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch("ccswap.update_check.check_for_update", return_value=None):
            cli.main()
        return switcher_cls.return_value

    def test_disable_subcommand_forwards(self):
        switcher = self._run(["disable", "2"])
        switcher.set_account_disabled.assert_called_once_with("2", True)

    def test_enable_subcommand_forwards(self):
        switcher = self._run(["enable", "user@example.com"])
        switcher.set_account_disabled.assert_called_once_with("user@example.com", False)

    def test_relogin_subcommand_forwards(self):
        switcher = self._run(["relogin", "dev"])
        switcher.relogin_account.assert_called_once_with("dev")

    def test_legacy_disable_flag_forwards(self):
        switcher = self._run(["--disable-account", "3"])
        switcher.set_account_disabled.assert_called_once_with("3", True)

    def test_legacy_enable_flag_forwards(self):
        switcher = self._run(["--enable-account", "3"])
        switcher.set_account_disabled.assert_called_once_with("3", False)

    def test_disable_without_target_errors(self, capsys):
        with patch.object(sys, "argv", ["claude-swap", "disable"]):
            with pytest.raises(SystemExit) as excinfo:
                cli.main()
        assert excinfo.value.code == 2


class TestEmptyValueArguments:
    """A required value that arrives empty is a usage error, not a no-op.

    ``cswap export "$DEST"`` with an unset DEST used to match no branch of the
    dispatch chain and return from main() normally: exit 0, nothing printed,
    no file written, and no way for the calling script to notice.
    """

    def _run(self, argv, capsys):
        with patch("ccswap.cli.ClaudeAccountSwitcher") as switcher_cls, \
             patch.object(sys, "argv", ["claude-swap", *argv]), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch("ccswap.update_check.check_for_update", return_value=None):
            code = 0
            try:
                cli.main()
            except SystemExit as exc:
                code = exc.code or 0
        return code, capsys.readouterr(), switcher_cls

    @pytest.mark.parametrize(
        "argv",
        [
            ["remove", ""],
            ["disable", ""],
            ["enable", ""],
            ["relogin", ""],
            ["switch", ""],
            ["export", ""],
            ["import", ""],
            ["import-usage", ""],
            ["--remove-account", ""],
            ["--disable-account", ""],
            ["--enable-account", ""],
            ["--switch-to", ""],
            ["--export", ""],
            ["--import", ""],
            ["--import-usage", ""],
        ],
    )
    def test_empty_value_is_rejected(self, argv, capsys):
        code, captured, switcher_cls = self._run(argv, capsys)
        assert code == 2, f"{argv} exited {code} having printed {captured.out!r}"
        assert "requires a non-empty" in captured.err
        switcher_cls.assert_not_called()

    def test_empty_value_is_blamed_before_its_modifiers(self, capsys):
        """The empty PATH is the error, not the --account that accompanied it."""
        _, captured, _ = self._run(["export", "", "--account", "1"], capsys)
        assert "'export' requires a non-empty PATH" in captured.err

    def test_add_token_still_accepts_an_empty_value(self, capsys):
        """``--add-token`` uses const="" to mean "prompt me", so it is exempt."""
        code, captured, switcher_cls = self._run(["--add-token"], capsys)
        assert code == 0, captured.err
        switcher_cls.return_value.add_account_from_token.assert_called_once_with(
            token="", email=None, slot=None
        )

    def test_a_whitespace_only_path_is_still_a_path(self, capsys):
        """A filename of spaces is legal on POSIX; only an empty value is rejected."""
        with patch("ccswap.transfer.export_accounts") as export_accounts:
            code, captured, _ = self._run(["export", " "], capsys)
        assert code == 0, captured.err
        assert export_accounts.call_args.args[1] == " "


def test_importing_the_module_allocates_no_temp_dir(tmp_path, tmp_path_factory):
    """Import must allocate nothing; the fixture must allocate inside basetemp.

    The child gets a private TMPDIR of its own rather than watching the shared
    system one, which several checkouts write to concurrently. Both halves are
    needed: re-adding the module-level ``mkdtemp`` is caught only by the empty
    private tmp, and a fixture allocating outside basetemp only by containment.
    """
    child_tmp = tmp_path / "childtmp"
    child_tmp.mkdir()
    child = subprocess.run(
        [sys.executable, "-c",
         "import sys; sys.path.insert(0, sys.argv[1]); import tests.test_cli",
         str(Path(__file__).resolve().parent.parent)],
        capture_output=True, text=True,
        env=_subprocess_env(TMPDIR=str(child_tmp)), timeout=120,
    )
    assert child.returncode == 0, child.stderr
    allocated = list(child_tmp.iterdir())
    assert not allocated, f"import allocated {[a.name for a in allocated]}"

    home = Path(_subprocess_env()["HOME"])
    assert home.is_dir(), f"the isolated HOME is not a real directory: {home}"
    assert home.is_relative_to(tmp_path_factory.getbasetemp()), f"{home} escapes basetemp"


class TestImportUsageCli:
    def _dispatch(self, argv):
        with patch("ccswap.cli.ClaudeAccountSwitcher") as switcher_cls, \
             patch("ccswap.transfer.import_usage") as import_fn, \
             patch.object(sys, "argv", argv), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch("ccswap.update_check.check_for_update", return_value=None):
            cli.main()
        return switcher_cls, import_fn

    def test_subcommand_dispatches_with_its_hold(self):
        switcher_cls, import_fn = self._dispatch(
            ["cswap", "import-usage", "-", "--hold", "600"]
        )
        import_fn.assert_called_once_with(
            switcher_cls.return_value, "-", hold_s=600.0
        )

    def test_no_hold_leaves_holds_alone(self):
        switcher_cls, import_fn = self._dispatch(
            ["cswap", "import-usage", "/tmp/usage.json"]
        )
        import_fn.assert_called_once_with(
            switcher_cls.return_value, "/tmp/usage.json", hold_s=None
        )

    def test_zero_hold_reaches_the_import_to_lift_holds(self):
        switcher_cls, import_fn = self._dispatch(
            ["cswap", "import-usage", "-", "--hold", "0"]
        )
        import_fn.assert_called_once_with(
            switcher_cls.return_value, "-", hold_s=0.0
        )

    @pytest.mark.parametrize("argv,message", [
        (["cswap", "list", "--hold", "60"], "--hold can only be used with 'import-usage'"),
        (["cswap", "import-usage", "-", "--hold", "-1"], "--hold must be a non-negative"),
        (["cswap", "import-usage", "-", "--hold", "inf"], "--hold must be a non-negative"),
    ])
    def test_hold_is_validated(self, argv, message, capsys):
        with patch.object(sys, "argv", argv):
            with pytest.raises(SystemExit) as exc:
                cli.main()
        assert exc.value.code == 2
        assert message in capsys.readouterr().err


def test_codex_redeem_json_requires_yes(capsys):
    with pytest.raises(SystemExit) as exc:
        cli._codex_command(["redeem-reset", "1", "--json"])
    assert exc.value.code == 2
    assert "--json requires --yes" in capsys.readouterr().err


def test_codex_redeem_dispatch():
    with patch.object(cli, "CodexAccountSwitcher") as switcher:
        cli._codex_command(["redeem-reset", "one@example.com", "--yes", "--json"])
    switcher.return_value.redeem_reset.assert_called_once_with(
        "one@example.com", assume_yes=True, json_output=True
    )


def test_codex_redeem_error_uses_json_envelope(capsys):
    from ccswap.exceptions import SwitchError
    with patch.object(cli, "CodexAccountSwitcher") as switcher:
        switcher.return_value.redeem_reset.side_effect = SwitchError("unknown code")
        with pytest.raises(SystemExit) as exc:
            cli._codex_command(["redeem-reset", "1", "--yes", "--json"])
    assert exc.value.code == 1
    output = capsys.readouterr()
    assert output.err == ""
    assert json.loads(output.out) == {
        "schemaVersion": 1,
        "error": {"type": "SwitchError", "message": "unknown code"},
    }


class TestPersonAtTerminal:
    """The main dispatch tells the switcher whether a person can answer a system
    prompt; only then may the Keychain migration wait for the permission window."""

    @staticmethod
    def _run(argv: list[str], *, tty: bool) -> bool:
        """Run ``cswap <argv>`` with stdin and stderr as terminals or not, and
        return the ``interactive`` value the switcher was built with."""
        with patch("ccswap.cli.ClaudeAccountSwitcher") as switcher_cls, \
             patch.object(sys, "argv", ["claude-swap", *argv]), \
             patch.object(sys.stdin, "isatty", return_value=tty), \
             patch.object(sys.stderr, "isatty", return_value=tty), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch("ccswap.update_check.check_for_update", return_value=None):
            switcher_cls.return_value.list_accounts.return_value = {}
            cli.main()
        return switcher_cls.call_args.kwargs["interactive"]

    def test_human_command_in_a_terminal(self):
        assert self._run(["--list"], tty=True) is True

    def test_json_in_a_terminal_is_not_a_person(self):
        assert self._run(["--list", "--json"], tty=True) is False

    def test_no_terminal_is_not_a_person(self):
        assert self._run(["--list"], tty=False) is False

    def test_either_stream_redirected_is_not_a_person(self):
        args = cli.argparse.Namespace(json=False, menubar=False)
        with patch.object(sys.stdin, "isatty", return_value=True), \
             patch.object(sys.stderr, "isatty", return_value=False):
            assert cli._person_at_terminal(args) is False
        with patch.object(sys.stdin, "isatty", return_value=False), \
             patch.object(sys.stderr, "isatty", return_value=True):
            assert cli._person_at_terminal(args) is False

    def test_menubar_is_not_a_person(self):
        args = cli.argparse.Namespace(json=False, menubar=True)
        with patch.object(sys.stdin, "isatty", return_value=True), \
             patch.object(sys.stderr, "isatty", return_value=True):
            assert cli._person_at_terminal(args) is False

    def test_closed_stream_is_not_a_person(self):
        args = cli.argparse.Namespace(json=False, menubar=False)
        with patch.object(sys.stdin, "isatty", side_effect=ValueError("closed")):
            assert cli._person_at_terminal(args) is False


class TestTuiAutoFlag:
    """`ccswap tui --auto` opens the TUI on the auto view with the engine
    LIVE, the flag itself is the go-live consent. Without it, `ccswap tui`
    opens the dashboard."""

    @pytest.mark.parametrize(
        ("flags", "start", "mouse"),
        [
            ((), "dashboard", True),
            (("--auto",), "auto", True),
            (("--auto", "--no-mouse"), "auto", False),
        ],
    )
    def test_tui_passes_start_and_mouse(self, monkeypatch, flags, start, mouse):
        import ccswap.cli as cli
        called = {}

        def fake_run(switcher, start="dashboard", mouse=True):
            called.update(start=start, mouse=mouse)
            return 0

        import ccswap.tui as tui_pkg
        monkeypatch.setattr(tui_pkg, "run", fake_run)
        monkeypatch.setattr("sys.argv", ["cswap", "tui", *flags])
        with pytest.raises(SystemExit):
            cli.main()
        assert called == {"start": start, "mouse": mouse}

    def test_auto_flag_is_refused_where_it_does_nothing(self, capsys):
        """`--auto` is read only by the tui branch.

        Dropped in silence anywhere else, a flag that means "start switching
        accounts" would let `ccswap watch --auto` look like it worked.
        """
        with patch.object(sys, "argv", ["ccswap", "watch", "--auto"]):
            with pytest.raises(SystemExit) as excinfo:
                cli.main()
        assert excinfo.value.code == 2
        assert "--auto can only be used with 'tui'" in capsys.readouterr().err


class TestNativeTlsFallback:
    def test_a_failed_injection_says_so(self, monkeypatch, caplog):
        monkeypatch.setitem(sys.modules, "truststore", None)  # import raises

        cli._use_native_tls()

        assert "certificate store cannot be used" in caplog.text


@pytest.mark.skipif(os.name == "nt", reason="os.kill ends the process on Windows")
@pytest.mark.parametrize("verb", ["list", "status"])
def test_sigterm_lets_a_renewal_in_a_worker_finish(verb, temp_home, monkeypatch):
    """The old refresh token is spent once the server answers, so the renewed
    login has to be saved before the process goes."""
    saved = []

    def renew(*_args):
        time.sleep(0.1)  # the main thread is waiting on the pool by now
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(0.3)
        saved.append(True)

    def collect(self, *_args, **_kwargs):
        with ThreadPoolExecutor() as pool:
            list(pool.map(renew, [1]))

    monkeypatch.setattr(ClaudeAccountSwitcher, "list_accounts", collect)
    monkeypatch.setattr(ClaudeAccountSwitcher, "status", collect)
    argv = ["ccswap", verb, "--json"] + (["--provider", "claude"] if verb == "list" else [])
    monkeypatch.setattr(sys, "argv", argv)

    with pytest.raises(SystemExit) as exc:
        cli.main()

    assert exc.value.code == 143
    assert saved == [True]


def test_list_keeps_the_default_sigterm_for_other_providers(temp_home, monkeypatch):
    """Antigravity restores a rotated login after the process dies; exiting
    through its call would drop the login instead."""
    before = signal.getsignal(signal.SIGTERM)
    seen = {}

    class Other:
        def list_payload(self, *_args):
            seen["other"] = signal.getsignal(signal.SIGTERM)
            return {"accounts": []}

    def claude(self, *_args, **_kwargs):
        seen["claude"] = signal.getsignal(signal.SIGTERM)
        return {"accounts": []}

    monkeypatch.setattr(cli, "_new_provider", lambda *_: Other())
    monkeypatch.setattr(ClaudeAccountSwitcher, "list_accounts", claude)
    monkeypatch.setattr(sys, "argv", ["ccswap", "list", "--json"])
    cli.main()

    assert seen["claude"] is not before
    assert seen["other"] is before
