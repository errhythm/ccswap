"""Reloading Codex's shared background server after an account switch."""

from __future__ import annotations

import json
import os
import subprocess
from subprocess import CompletedProcess

import pytest

from ccswap import codex, codex_daemon as cd
from ccswap.autoswitch import TickOutcome
from ccswap.codex_autoswitch import CodexAutoSwitchEngine
from ccswap.settings import AutoSwitchSettings

from tests.test_codex import _auth, _write_live
from tests.test_codex_autoswitch import FakeCodexSwitcher, _account

DAEMON = "/x/bin/codex app-server --listen unix:// -c a=b --managed-daemon"
UPDATER = "/x/bin/codex app-server daemon pid-update-loop"


def _scan(monkeypatch, *, pgrep: CompletedProcess, ps: str = ""):
    calls = []

    def run(cmd, **_):
        calls.append(cmd)
        if cmd[0] == "pgrep":
            return pgrep
        return CompletedProcess(cmd, 0, stdout=ps)

    monkeypatch.setattr(cd.sys, "platform", "darwin")
    monkeypatch.setattr(cd.subprocess, "run", run)
    return calls


@pytest.mark.parametrize("command,expected", [
    (DAEMON, True),
    (UPDATER, True),
    ("/x/bin/codex", False),
    ("codex exec hi", False),
    ("codex --no-daemon", False),
    ("codex app-server proxy", False),
    ("/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex app-server", False),
])
def test_only_the_shared_server_is_not_a_session(command, expected):
    assert cd._is_daemon_process(command) is expected


def test_server_alone_is_no_session(monkeypatch):
    _scan(monkeypatch, pgrep=CompletedProcess([], 0, stdout="1863\n39489\n"),
          ps=f" 1863 {UPDATER}\n39489 {DAEMON}\n")
    assert cd.sessions_running() is False


def test_tui_beside_the_server_is_a_session(monkeypatch):
    calls = _scan(monkeypatch, pgrep=CompletedProcess([], 0, stdout="39489\n500\n"),
                  ps=f"39489 {DAEMON}\n  500 /Users/me/.local/bin/codex\n")
    assert cd.sessions_running() is True
    assert calls[1] == ["ps", "-o", "pid=,args=", "-p", "39489,500"]


def test_no_codex_process_is_no_session(monkeypatch):
    _scan(monkeypatch, pgrep=CompletedProcess([], 1, stdout=""))
    assert cd.sessions_running() is False


@pytest.mark.parametrize("pgrep", [CompletedProcess([], 2, stdout="")])
def test_failed_scan_is_unknown(monkeypatch, pgrep):
    _scan(monkeypatch, pgrep=pgrep)
    assert cd.sessions_running() is None


def test_scan_that_cannot_run_is_unknown(monkeypatch):
    monkeypatch.setattr(cd.sys, "platform", "darwin")

    def boom(*_, **__):
        raise OSError("no pgrep")

    monkeypatch.setattr(cd.subprocess, "run", boom)
    assert cd.sessions_running() is None


def test_windows_is_unknown(monkeypatch):
    monkeypatch.setattr(cd.sys, "platform", "win32")
    assert cd.sessions_running() is None


def _codex_cli(monkeypatch, *, version: CompletedProcess | Exception,
               restart: CompletedProcess | None = None):
    calls = []

    def run(cmd, **kwargs):
        calls.append((cmd, kwargs.get("env")))
        result = version if cmd[-1] == "version" else restart
        if isinstance(result, Exception):
            raise result
        assert result is not None, "restart was not expected"
        return result

    monkeypatch.setattr(cd, "_codex_binary", lambda codex_home: "/bin/codex")
    monkeypatch.setattr(cd.spawn, "run", run)
    return calls


def _status(status: str, rc: int = 0) -> CompletedProcess:
    return CompletedProcess([], rc, stdout=json.dumps({"status": status}) + "\n")


SERVER_ENV = {"HOME": "/home/me", "PATH": "/usr/bin"}


def _idle_server(monkeypatch, *, sessions=False, clients=False, env=SERVER_ENV):
    monkeypatch.setattr(cd, "sessions_running", lambda: sessions)
    monkeypatch.setattr(cd, "daemon_pid", lambda codex_home: 4242)
    monkeypatch.setattr(cd, "clients_connected", lambda codex_home, pid: clients)
    monkeypatch.setattr(cd, "_restart_environment", lambda codex_home, pid: env)


@pytest.mark.real_codex_daemon
def test_idle_server_is_restarted_with_its_own_environment(monkeypatch, tmp_path):
    calls = _codex_cli(monkeypatch, version=_status("running"),
                       restart=CompletedProcess([], 0, stdout='{"stage":"x"}\n'
                                                + json.dumps({"status": "restarted"})))
    _idle_server(monkeypatch)

    assert cd.reload_after_switch(tmp_path) == cd.RESTARTED
    assert [c[0][-1] for c in calls] == ["version", "restart"]
    assert calls[1][1] == SERVER_ENV


@pytest.mark.real_codex_daemon
@pytest.mark.parametrize("state,outcome", [
    ({"sessions": True}, cd.SKIPPED_SESSIONS),
    ({"sessions": None}, cd.UNKNOWN),
    ({"clients": True}, cd.SKIPPED_SESSIONS),
    ({"clients": None}, cd.UNKNOWN),
    ({"env": None}, cd.UNKNOWN),
], ids=["session", "scan-unknown", "client", "client-unknown", "env-unreadable"])
def test_server_is_left_alone_unless_it_is_safe(monkeypatch, tmp_path, state, outcome):
    calls = _codex_cli(monkeypatch, version=_status("running"))
    _idle_server(monkeypatch, **state)

    assert cd.reload_after_switch(tmp_path) == outcome
    assert [c[0][-1] for c in calls] == ["version"]


@pytest.mark.real_codex_daemon
def test_no_server_means_nothing_to_restart(monkeypatch, tmp_path):
    _codex_cli(monkeypatch, version=_status("notRunning"))
    monkeypatch.setattr(cd, "sessions_running", lambda: pytest.fail("no scan needed"))
    assert cd.reload_after_switch(tmp_path) == cd.NOT_RUNNING


@pytest.mark.real_codex_daemon
def test_missing_codex_cli_without_a_socket_means_no_server(monkeypatch, tmp_path):
    monkeypatch.setattr(cd.shutil, "which", lambda name: None)
    assert cd.reload_after_switch(tmp_path) == cd.NOT_RUNNING


@pytest.mark.real_codex_daemon
def test_missing_codex_cli_beside_a_socket_has_its_own_outcome(monkeypatch, tmp_path):
    monkeypatch.setattr(cd.shutil, "which", lambda name: None)
    sock = cd._control_socket(tmp_path)
    sock.parent.mkdir(parents=True)
    sock.symlink_to(tmp_path / "gone")
    assert cd.reload_after_switch(tmp_path) == cd.NO_CLI
    hint = codex._codex_restart_hint(cd.NO_CLI)
    assert "Couldn't find the codex command" in hint and cd.RESTART_COMMAND not in hint


# Codex 0.179's answers, from a throwaway CODEX_HOME.
NOT_LISTENING = ("Error: failed to connect to /tmp/h/app-server-control/app-server-control.sock"
                 "\n\nCaused by:\n    No such file or directory (os error 2)\n")


@pytest.mark.parametrize("completed,expected", [
    (_status("running"), True),
    (_status("stopped"), False),
    (_status("starting"), None),
    (CompletedProcess([], 1, stdout="", stderr=NOT_LISTENING), False),
    (CompletedProcess([], 1, stdout="", stderr=NOT_LISTENING.replace(
        "No such file or directory (os error 2)", "Connection refused (os error 61)")), False),
    (CompletedProcess([], 2, stdout="", stderr="error: unrecognized subcommand 'daemon'\n"), False),
    (CompletedProcess([], 1, stdout="", stderr="Error: permission denied\n"), None),
    (CompletedProcess([], 0, stdout="garbage", stderr=""), None),
], ids=["running", "stopped", "other-status", "no-socket", "stale-socket", "old-cli",
        "other-error", "no-json"])
def test_daemon_running_says_no_only_when_there_is_no_server(monkeypatch, completed, expected):
    monkeypatch.setattr(cd.spawn, "run", lambda cmd, **_: completed)
    assert cd.daemon_running("/bin/codex") is expected


def test_launchd_path_falls_back_to_the_managed_cli(monkeypatch, tmp_path):
    monkeypatch.setattr(cd.shutil, "which", lambda name: None)
    managed = tmp_path / "packages/app-server-daemon/current/bin/codex"
    managed.parent.mkdir(parents=True)
    managed.write_text("#!/bin/sh\n")
    managed.chmod(0o755)
    assert cd._codex_binary(tmp_path) == str(managed)


@pytest.mark.real_codex_daemon
def test_unreadable_server_status_is_unknown(monkeypatch, tmp_path):
    _codex_cli(monkeypatch, version=subprocess.TimeoutExpired("codex", 15))
    assert cd.reload_after_switch(tmp_path) == cd.UNKNOWN


@pytest.mark.real_codex_daemon
@pytest.mark.parametrize("restart", [
    _status("restarted", rc=1),
    CompletedProcess([], 0, stdout="no json"),
])
def test_failed_restart_is_reported(monkeypatch, tmp_path, restart):
    _codex_cli(monkeypatch, version=_status("running"), restart=restart)
    _idle_server(monkeypatch)
    assert cd.reload_after_switch(tmp_path) == cd.FAILED


def _lsof(monkeypatch, tmp_path, stdout: str, rc: int = 0):
    sock = cd._control_socket(tmp_path)
    sock.parent.mkdir(parents=True)
    target = tmp_path / "daemon.sock"
    target.touch()
    sock.symlink_to(target)
    monkeypatch.setattr(cd.subprocess, "run",
                        lambda cmd, **_: CompletedProcess(cmd, rc, stdout=stdout))
    return target


def test_listener_alone_is_no_client(monkeypatch, tmp_path):
    target = _lsof(monkeypatch, tmp_path, "")
    monkeypatch.setattr(cd.subprocess, "run", lambda cmd, **_: CompletedProcess(
        cmd, 0, stdout=f"p4242\nf7\nn->0x1\nf31\nn{target}\n"))
    assert cd.clients_connected(tmp_path, 4242) is False


def test_accepted_connection_is_a_client(monkeypatch, tmp_path):
    target = _lsof(monkeypatch, tmp_path, "")
    monkeypatch.setattr(cd.subprocess, "run", lambda cmd, **_: CompletedProcess(
        cmd, 0, stdout=f"p4242\nf31\nn{target}\nf34\nn{target}\n"))
    assert cd.clients_connected(tmp_path, 4242) is True


def test_no_listener_or_failed_lsof_is_unknown(monkeypatch, tmp_path):
    _lsof(monkeypatch, tmp_path, "p4242\nf7\nn->0x1\n")
    assert cd.clients_connected(tmp_path, 4242) is None

    def no_lsof(cmd, **_):
        raise FileNotFoundError("lsof")

    for platform in ("linux", "darwin"):
        monkeypatch.setattr(cd.sys, "platform", platform)
        monkeypatch.setattr(cd.subprocess, "run", no_lsof)
        assert cd.clients_connected(tmp_path, 4242) is None
    monkeypatch.setattr(cd.subprocess, "run",
                        lambda cmd, **_: CompletedProcess(cmd, 1, stdout=""))
    assert cd.clients_connected(tmp_path, 4242) is None


def test_restart_environment_drops_only_codex_helper_dirs(monkeypatch, tmp_path):
    arg0 = tmp_path / "tmp/arg0-macos/codex-arg0abc"
    tools = tmp_path / "packages/standalone/releases/0.179.0-aarch64-apple-darwin/codex-path"
    mine = tmp_path / "bin"
    monkeypatch.setattr(cd, "_process_environment", lambda pid: {
        "HOME": "/home/me",
        "PATH": os.pathsep.join([str(arg0), str(tools), str(mine), "/opt/bin", "/usr/bin"]),
    })
    monkeypatch.delenv("CODEX_HOME", raising=False)
    env = cd._restart_environment(tmp_path, 4242)
    assert env == {"HOME": "/home/me",
                   "PATH": os.pathsep.join([str(mine), "/opt/bin", "/usr/bin"])}

    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    assert cd._restart_environment(tmp_path, 4242)["CODEX_HOME"] == str(tmp_path)


def test_daemon_pid_must_be_the_managed_server(monkeypatch, tmp_path):
    record = tmp_path / "app-server-daemon/daemon.pid"
    record.parent.mkdir()
    record.write_text(json.dumps({"pid": 4242}))
    monkeypatch.setattr(cd.subprocess, "run",
                        lambda cmd, **_: CompletedProcess(cmd, 0, stdout=DAEMON + "\n"))
    assert cd.daemon_pid(tmp_path) == 4242
    monkeypatch.setattr(cd.subprocess, "run",
                        lambda cmd, **_: CompletedProcess(cmd, 0, stdout="/bin/zsh\n"))
    assert cd.daemon_pid(tmp_path) is None


# --- switch_to and the hints built from its outcome ---------------------------


@pytest.fixture
def two_accounts(tmp_path, monkeypatch):
    backup = tmp_path / "backup"
    home = tmp_path / "codex-home"
    home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setattr(codex, "get_backup_root", lambda: backup)
    instance = codex.CodexAccountSwitcher()
    _write_live(home, _auth("one@example.com", "account-one"))
    instance.add_account(assume_yes=True)
    _write_live(home, _auth("two@example.com", "account-two"))
    instance.add_account(assume_yes=True)
    return instance, home


@pytest.mark.parametrize("outcome,text", [
    (cd.RESTARTED, "Restarted Codex's background server"),
    (cd.SKIPPED_SESSIONS, "codex app-server daemon restart"),
    (cd.FAILED, "Couldn't restart"),
    (cd.UNKNOWN, "codex app-server daemon restart"),
])
def test_switch_reloads_the_server_after_writing_the_login(
    two_accounts, monkeypatch, capsys, outcome, text
):
    instance, home = two_accounts
    seen = []

    def reload(codex_home=None):
        # The new login is on disk before the server is asked to reload it.
        seen.append((codex_home, json.loads((home / "auth.json").read_text())))
        return outcome

    monkeypatch.setattr(cd, "reload_after_switch", reload)

    result = instance.switch_to("1")

    assert seen == [(home, _auth("one@example.com", "account-one"))]
    assert result["daemon"] == outcome
    assert text in result["note"]
    out = capsys.readouterr().out
    # Said before the (possibly slow) checks start, then the outcome.
    assert out.index("Switched to Codex Account 1") < out.index("Checking Codex's background server")
    assert text in out


def test_switch_can_leave_the_reload_to_the_caller(two_accounts, monkeypatch):
    instance, _home = two_accounts
    monkeypatch.setattr(cd, "reload_after_switch",
                        lambda codex_home=None: pytest.fail("caller reloads it"))

    result = instance.switch(json_output=True, reload_daemon=False)

    assert result["switched"] and result["daemon"] == cd.PENDING
    assert result["note"] == codex._codex_restart_hint(cd.PENDING)


def test_already_active_switch_leaves_the_server_alone(two_accounts, monkeypatch):
    instance, _home = two_accounts
    monkeypatch.setattr(cd, "reload_after_switch",
                        lambda codex_home=None: pytest.fail("no reload for a no-op"))

    result = instance.switch_to("2", json_output=True)

    assert result["switched"] is False
    assert "daemon" not in result


def test_auto_switch_warning_reports_the_restart(tmp_path):
    class Restarting(FakeCodexSwitcher):
        def switch_to(self, number, *, json_output):
            return {**super().switch_to(number, json_output=json_output),
                    "daemon": cd.RESTARTED}

    switcher = Restarting(tmp_path, (_account("1", 95, active=True), _account("2", 20)))
    events = []
    engine = CodexAutoSwitchEngine(switcher, AutoSwitchSettings(), events.append,
                                   clock=lambda: 1_000)

    assert engine.tick() is TickOutcome.SWITCHED
    assert events[-1].warnings == [codex._codex_restart_hint(cd.RESTARTED)]
