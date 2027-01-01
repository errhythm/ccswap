"""Reloading Codex's shared background server after an account switch."""

from __future__ import annotations

import json
import os
import subprocess
import threading
from pathlib import Path
from subprocess import CompletedProcess
from types import SimpleNamespace

import pytest

from ccswap import codex, codex_daemon as cd
from ccswap.autoswitch import TickOutcome
from ccswap.codex_autoswitch import CodexAutoSwitchEngine
from ccswap.settings import AutoSwitchSettings

from tests.test_codex import _auth, _write_live
from tests.test_codex_autoswitch import FakeCodexSwitcher, _account

DAEMON = "/x/bin/codex app-server --listen unix:// -c a=b --managed-daemon"
UPDATER = "/x/bin/codex app-server daemon pid-update-loop"


@pytest.fixture(autouse=True)
def _posix_uid(monkeypatch):
    # The scan tests pretend to be macOS; Windows has no os.getuid.
    monkeypatch.setattr(os, "getuid", lambda: 501, raising=False)


def _scan(monkeypatch, *, pgrep: CompletedProcess, ps: str = ""):
    calls = []

    def run(cmd, **_):
        cmd = [os.path.basename(cmd[0]), *cmd[1:]]  # spawn.run resolves the path
        calls.append(cmd)
        if cmd[0] == "pgrep":
            return pgrep
        return CompletedProcess(cmd, 0, stdout=ps)

    monkeypatch.setattr(cd.sys, "platform", "darwin")
    monkeypatch.setattr(cd.subprocess, "run", run)
    monkeypatch.setattr(cd, "_process_argv", lambda pid: None)  # judge from ps
    return calls


@pytest.mark.parametrize("command,expected", [
    (DAEMON, True),
    (UPDATER, True),
    ("/x/bin/codex", False),
    ("codex exec hi", False),
    ("codex --no-daemon", False),
    ("codex app-server proxy", False),
    ("/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex app-server", False),
    ('codex exec "is codex app-server --managed-daemon slow?"', False),
    ("codex exec app-server daemon", False),
    ("/Users/me/Library/Application Support/x/codex app-server daemon pid-update-loop", True),
])
def test_only_the_shared_server_is_not_a_session(command, expected):
    assert cd._is_daemon_process(command) is expected


def test_server_alone_is_no_session(monkeypatch):
    _scan(monkeypatch, pgrep=CompletedProcess([], 0, stdout="1863\n39489\n"),
          ps=f" 1863 S    {UPDATER}\n39489 Ss   {DAEMON}\n")
    assert cd.sessions_running() is False


def test_tui_beside_the_server_is_a_session(monkeypatch):
    calls = _scan(monkeypatch, pgrep=CompletedProcess([], 0, stdout="39489\n500\n"),
                  ps=f"39489 Ss   {DAEMON}\n  500 S+   /Users/me/.local/bin/codex\n")
    assert cd.sessions_running() is True
    assert calls[0] == ["pgrep", "-x", "-u", str(os.getuid()), "codex"]
    assert calls[1] == ["ps", "-o", "pid=,stat=,args=", "-p", "39489,500"]


def test_an_unreaped_old_server_is_no_session(monkeypatch):
    # Right after a restart the old server can linger as a zombie named codex.
    _scan(monkeypatch, pgrep=CompletedProcess([], 0, stdout="45\n195\n"),
          ps=f"   45 Z    [codex] <defunct>\n  195 Ss   {DAEMON}\n")
    assert cd.sessions_running() is False


@pytest.mark.parametrize("argv,expected", [
    (["/x/bin/codex", "app-server", "--listen", "unix://", "--managed-daemon"], True),
    (["/x/bin/codex", "app-server", "daemon", "pid-update-loop"], True),
    (["/opt/codex stuff/codex", "app-server", "--managed-daemon"], True),
    (["codex", "exec", "codex app-server --managed-daemon"], False),
    (["codex", "app-server --managed-daemon"], False),
    (["codex"], False),
])
def test_exact_arguments_decide_when_readable(monkeypatch, argv, expected):
    _scan(monkeypatch, pgrep=CompletedProcess([], 0, stdout="7\n"), ps=f"7 S {' '.join(argv)}\n")
    monkeypatch.setattr(cd, "_process_argv", lambda pid: argv)
    assert cd.sessions_running() is (not expected)


def test_a_real_process_arguments_are_read_exactly():
    import sys as _sys

    if _sys.platform != "darwin" and not _sys.platform.startswith("linux"):
        pytest.skip("macOS and Linux only")
    # cat blocks on its stdin pipe and never re-execs (sh would exec its last
    # command, so its arguments could change under the test).
    expected = ["/bin/cat", "--", "-", "two words", "--managed-daemon"]
    child = subprocess.Popen(expected, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
    try:
        import time as _time

        deadline = _time.monotonic() + 10  # until exec has happened, even on a busy machine
        while (argv := cd._process_argv(child.pid)) != expected and _time.monotonic() < deadline:
            _time.sleep(0.05)
        assert argv == expected
    finally:
        child.kill()
        child.wait()


def test_no_codex_process_is_no_session(monkeypatch):
    _scan(monkeypatch, pgrep=CompletedProcess([], 1, stdout=""))
    assert cd.sessions_running() is False


def test_failed_ps_is_unknown_not_idle(monkeypatch):
    _scan(monkeypatch, pgrep=CompletedProcess([], 0, stdout="500\n"))
    monkeypatch.setattr(cd.subprocess, "run", lambda cmd, **_: (
        CompletedProcess(cmd, 0, stdout="500\n") if "pgrep" in cmd[0]
        else CompletedProcess(cmd, 1, stdout="")))
    assert cd.sessions_running() is None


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


def test_old_cli_beside_a_control_socket_is_unknown(monkeypatch, tmp_path):
    # Another install may run the server this CLI doesn't know about.
    sock = cd._control_socket(tmp_path)
    sock.parent.mkdir(parents=True)
    sock.touch()
    monkeypatch.setattr(cd.spawn, "run", lambda cmd, **_: CompletedProcess(
        [], 2, stdout="", stderr="error: unrecognized subcommand 'daemon'\n"))
    assert cd.daemon_running("/bin/codex", tmp_path) is None


def test_managed_cli_is_preferred_over_path(monkeypatch, tmp_path):
    monkeypatch.setattr(cd.shutil, "which", lambda name: "/usr/local/bin/codex")
    assert cd._codex_binary(tmp_path) == "/usr/local/bin/codex"
    managed = tmp_path / "packages/app-server-daemon/current/bin/codex"
    managed.parent.mkdir(parents=True)
    managed.write_text("#!/bin/sh\n")
    managed.chmod(0o755)
    assert cd._codex_binary(tmp_path) == str(managed)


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


def test_linux_lsof_names_carry_a_type_suffix(monkeypatch, tmp_path):
    # lsof 4.95 on Linux: "n<path> type=STREAM".
    target = _lsof(monkeypatch, tmp_path, "")
    monkeypatch.setattr(cd.subprocess, "run", lambda cmd, **_: CompletedProcess(
        cmd, 0, stdout=f"p4242\nf7\nntype=STREAM\nf31\nn{target} type=STREAM\n"))
    assert cd.clients_connected(tmp_path, 4242) is False
    monkeypatch.setattr(cd.subprocess, "run", lambda cmd, **_: CompletedProcess(
        cmd, 0, stdout=f"p4242\nf31\nn{target} type=STREAM\nf34\nn{target} type=STREAM\n"))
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
    monkeypatch.setattr(cd, "_process_cwd", lambda pid: None)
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


def test_restart_environment_with_another_codex_home_does_not_grow(monkeypatch, tmp_path):
    # The standalone CLI's tools live under ~/.codex even when CODEX_HOME is elsewhere.
    tools = "/home/me/.codex/packages/standalone/releases/0.180.0/codex-path"
    arg0 = "/home/me/.codex/tmp/arg0-linux/codex-arg0xyz"
    monkeypatch.setattr(cd, "_process_cwd", lambda pid: None)
    monkeypatch.setattr(cd, "_process_environment", lambda pid: {
        "HOME": "/home/me", "CODEX_HOME": "~/alt",
        "PATH": os.pathsep.join([tools, arg0, tools, "/usr/bin", "/opt/bin", "/usr/bin"]),
    })
    monkeypatch.delenv("CODEX_HOME", raising=False)
    env = cd._restart_environment(tmp_path / "alt", 4242)
    assert env["PATH"] == os.pathsep.join(["/usr/bin", "/opt/bin"])
    assert env["CODEX_HOME"] == str(tmp_path / "alt")  # expanded, as ccswap resolved it


def test_restart_environment_takes_the_real_cwd_and_drops_codex_internals(monkeypatch, tmp_path):
    monkeypatch.setattr(cd, "_process_cwd", lambda pid: str(tmp_path))
    monkeypatch.setattr(cd, "_process_environment", lambda pid: {
        "HOME": "/home/me", "PATH": "/usr/bin", "PWD": "/stale",
        "CODEX_INTERNAL_APP_SERVER_REMOTE_CONTROL_DISABLED": "1", "CODEX_SANDBOX": "keep",
    })
    monkeypatch.delenv("CODEX_HOME", raising=False)
    env = cd._restart_environment(tmp_path, 4242)
    assert env == {"HOME": "/home/me", "PATH": "/usr/bin", "PWD": str(tmp_path),
                   "CODEX_SANDBOX": "keep"}


def test_real_cwd_of_a_process_is_read(tmp_path):
    import sys as _sys

    if _sys.platform != "darwin" and not _sys.platform.startswith("linux"):
        pytest.skip("macOS and Linux only")
    child = subprocess.Popen(["sleep", "30"], cwd=tmp_path)
    try:
        assert os.path.realpath(cd._process_cwd(child.pid)) == os.path.realpath(tmp_path)
    finally:
        child.kill()
        child.wait()


def test_user_tmp_dirs_named_like_arg0_are_kept():
    assert not cd._codex_helper_dir("/home/u/tmp/arg0-notes/bin")
    assert cd._codex_helper_dir("/home/u/.codex/tmp/arg0-linux/codex-arg0abc")


@pytest.mark.real_codex_daemon
def test_relative_codex_home_is_made_absolute(monkeypatch, tmp_path):
    seen = []
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cd, "_check_and_restart", lambda home: seen.append(home) or cd.NOT_RUNNING)
    cd.reload_after_switch(Path("rel-home"))
    assert seen == [Path(os.path.realpath(tmp_path)) / "rel-home"]


def test_restart_runs_where_the_old_server_did(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(cd.spawn, "run", lambda cmd, **kw: seen.append(kw) or _status("restarted"))
    assert cd.restart_daemon("/bin/codex", {"PWD": str(tmp_path)})
    assert seen[-1]["cwd"] == str(tmp_path)
    assert cd.restart_daemon("/bin/codex", {"PWD": str(tmp_path / "gone")})
    assert "cwd" not in seen[-1]


@pytest.mark.real_codex_daemon
def test_undecodable_process_arguments_do_not_raise(monkeypatch):
    # A process's arguments can hold any bytes; the scan decodes them leniently.
    monkeypatch.setattr(cd.sys, "platform", "darwin")
    real = subprocess.run

    monkeypatch.setattr(cd, "_process_argv", lambda pid: None)

    def run(cmd, **kwargs):
        script = {"pgrep": "printf '77\\n'",
                  "ps": "printf '77 S codex exec \\377\\n'"}[os.path.basename(cmd[0])]
        return real(["sh", "-c", script], **kwargs)

    monkeypatch.setattr(cd.subprocess, "run", run)
    assert cd.sessions_running() is True


@pytest.mark.real_codex_daemon
def test_any_unexpected_error_is_unknown_not_raised(monkeypatch, tmp_path):
    _codex_cli(monkeypatch, version=_status("running"))
    monkeypatch.setattr(cd, "sessions_running", lambda: (_ for _ in ()).throw(ValueError("x")))
    assert cd.reload_after_switch(tmp_path, tmp_path / "state") == cd.UNKNOWN


@pytest.mark.real_codex_daemon
@pytest.mark.parametrize("settings,outcome", [
    ({"remoteControlEnabled": True}, cd.REMOTE_CONTROL),
    ({"remoteControlEnabled": False}, cd.RESTARTED),
    ("not json", cd.UNKNOWN),
])
def test_remote_control_keeps_the_server_running(monkeypatch, tmp_path, settings, outcome):
    path = tmp_path / "app-server-daemon/settings.json"
    path.parent.mkdir()
    path.write_text(settings if isinstance(settings, str) else json.dumps(settings))
    _codex_cli(monkeypatch, version=_status("running"), restart=_status("restarted"))
    _idle_server(monkeypatch)
    assert cd.reload_after_switch(tmp_path) == outcome
    if outcome == cd.REMOTE_CONTROL:
        assert "remote control" in codex._codex_restart_hint(outcome)


# --- retrying a reload a running session blocked ------------------------------


def _pending_setup(monkeypatch, tmp_path, *, pid=4242):
    home, state = tmp_path / "home", tmp_path / "state"
    sock = cd._control_socket(home)
    sock.parent.mkdir(parents=True)
    sock.touch()
    state.mkdir()
    monkeypatch.setattr(cd, "daemon_pid", lambda codex_home: pid)
    return home, state


@pytest.mark.real_codex_daemon
def test_skipped_reload_is_remembered_and_retried_once_idle(monkeypatch, tmp_path):
    home, state = _pending_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(cd, "_check_and_restart", lambda codex_home: cd.SKIPPED_SESSIONS)
    assert cd.reload_after_switch(home, state) == cd.SKIPPED_SESSIONS
    record = cd.read_pending(state, home)
    assert record is not None and record["daemonPid"] == 4242

    monkeypatch.setattr(cd, "sessions_running", lambda: True)
    monkeypatch.setattr(cd, "_check_and_restart", lambda codex_home: pytest.fail("busy"))
    assert cd.retry_pending(home, state) is None  # still busy
    assert cd.read_pending(state, home) is not None

    monkeypatch.setattr(cd, "sessions_running", lambda: False)
    monkeypatch.setattr(cd, "_check_and_restart", lambda codex_home: cd.RESTARTED)
    assert cd.retry_pending(home, state) == cd.RESTARTED
    assert cd.read_pending(state, home) is None
    assert cd.retry_pending(home, state) is None  # nothing left


@pytest.mark.real_codex_daemon
def test_retry_is_dropped_when_the_server_restarted_meanwhile(monkeypatch, tmp_path):
    home, state = _pending_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(cd, "_check_and_restart", lambda codex_home: cd.SKIPPED_SESSIONS)
    cd.reload_after_switch(home, state)
    monkeypatch.setattr(cd, "daemon_pid", lambda codex_home: 5555)  # a new server
    monkeypatch.setattr(cd, "sessions_running", lambda: pytest.fail("no scan needed"))
    assert cd.retry_pending(home, state) is None
    assert cd.read_pending(state, home) is None


@pytest.mark.real_codex_daemon
def test_retry_is_dropped_when_the_server_is_gone(monkeypatch, tmp_path):
    home, state = _pending_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(cd, "_check_and_restart", lambda codex_home: cd.SKIPPED_SESSIONS)
    cd.reload_after_switch(home, state)
    cd._control_socket(home).unlink()
    assert cd.retry_pending(home, state) is None
    assert cd.read_pending(state, home) is None


@pytest.mark.real_codex_daemon
def test_failed_or_stale_retry_is_not_repeated(monkeypatch, tmp_path):
    home, state = _pending_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(cd, "_check_and_restart", lambda codex_home: cd.SKIPPED_SESSIONS)
    cd.reload_after_switch(home, state)
    monkeypatch.setattr(cd, "sessions_running", lambda: False)
    monkeypatch.setattr(cd, "_check_and_restart", lambda codex_home: cd.FAILED)
    assert cd.retry_pending(home, state) == cd.FAILED
    assert cd.read_pending(state, home) is None  # reported once

    monkeypatch.setattr(cd, "_check_and_restart", lambda codex_home: cd.SKIPPED_SESSIONS)
    cd.reload_after_switch(home, state)
    monkeypatch.setattr(cd.time, "time", lambda: 10**12)
    assert cd.read_pending(state, home) is None


@pytest.mark.real_codex_daemon
def test_retry_skipped_again_keeps_the_switch_time(monkeypatch, tmp_path):
    home, state = _pending_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(cd, "_check_and_restart", lambda codex_home: cd.SKIPPED_SESSIONS)
    cd.reload_after_switch(home, state)
    first = cd.read_pending(state, home)
    monkeypatch.setattr(cd, "sessions_running", lambda: False)  # a client not named codex
    monkeypatch.setattr(cd.time, "time", lambda: first["since"] + 3600)
    assert cd.retry_pending(home, state) is None
    assert cd.read_pending(state, home) == first
    monkeypatch.setattr(cd.time, "time", lambda: first["since"] + cd._PENDING_MAX_AGE_S + 1)
    assert cd.retry_pending(home, state) is None  # given up after a day
    assert cd.read_pending(state, home) is None


@pytest.mark.real_codex_daemon
def test_retry_steps_aside_while_a_reload_holds_the_lock(monkeypatch, tmp_path):
    home, state = _pending_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(cd, "_check_and_restart", lambda codex_home: cd.SKIPPED_SESSIONS)
    cd.reload_after_switch(home, state)
    marker = cd.read_pending(state, home)
    held = cd._reload_lock(state)
    assert held.acquire(timeout=0)
    try:
        # Even a changed server pid must not let it touch the marker unlocked.
        monkeypatch.setattr(cd, "daemon_pid", lambda codex_home: 9999)
        monkeypatch.setattr(cd, "sessions_running", lambda: pytest.fail("no scan"))
        assert cd.retry_pending(home, state) is None
        assert cd.read_pending(state, home) == marker
        monkeypatch.setattr(cd, "_SWITCH_LOCK_WAIT_S", 0.1)
        assert cd.reload_after_switch(home, state) == cd.UNKNOWN  # gave up waiting
        queued = cd.read_pending(state, home)
        assert queued is not None and queued["daemonPid"] is None  # retried later
    finally:
        held.release()


@pytest.mark.real_codex_daemon
def test_retry_keeps_a_reload_queued_while_it_restarted(monkeypatch, tmp_path):
    home, state = _pending_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(cd, "_check_and_restart", lambda codex_home: cd.SKIPPED_SESSIONS)
    cd.reload_after_switch(home, state)
    monkeypatch.setattr(cd, "sessions_running", lambda: False)

    def restart_while_a_switch_queues(codex_home):
        # The switch timed out on the lock after this restart loaded the old login.
        monkeypatch.setattr(cd.time, "time", lambda: 10**9 + 5)
        cd._write_pending(state, home, None)
        return cd.RESTARTED

    monkeypatch.setattr(cd.time, "time", lambda: 10**9)
    monkeypatch.setattr(cd, "_check_and_restart", restart_while_a_switch_queues)
    assert cd.retry_pending(home, state) == cd.RESTARTED
    queued = cd.read_pending(state, home)
    assert queued is not None and queued["since"] == 10**9 + 5


@pytest.mark.real_codex_daemon
def test_switch_keeps_a_reload_queued_while_another_switch_restarted(monkeypatch, tmp_path):
    home, state = _pending_setup(monkeypatch, tmp_path)
    clock = [10**9]
    monkeypatch.setattr(cd.time, "time", lambda: clock[0])

    def restart_while_a_switch_queues(codex_home):
        clock[0] += 5
        cd._write_pending(state, home, None)  # switch B timed out on the lock
        return cd.RESTARTED

    monkeypatch.setattr(cd, "_check_and_restart", restart_while_a_switch_queues)
    assert cd.reload_after_switch(home, state) == cd.RESTARTED
    assert cd.read_pending(state, home) is not None


def test_unreadable_or_expired_marker_is_deleted(tmp_path):
    marker = tmp_path / cd.PENDING_FILENAME
    for body in ("not json", "{}", json.dumps({"codexHome": "x", "since": 1})):
        marker.write_text(body)
        assert cd.read_pending(tmp_path, tmp_path / "home") is None
        assert not marker.exists()
    marker.write_text(json.dumps({"codexHome": "x", "since": cd.time.time()}))
    assert cd.read_pending(tmp_path, tmp_path / "home") is None
    assert marker.exists()  # another Codex home's live marker is left alone


@pytest.mark.real_codex_daemon
def test_two_threads_never_reload_at_once(monkeypatch, tmp_path):
    import threading
    import time as _time

    home, state = _pending_setup(monkeypatch, tmp_path)
    active, overlap = [0], []

    def check(codex_home):
        active[0] += 1
        overlap.append(active[0])
        _time.sleep(0.2)
        active[0] -= 1
        return cd.RESTARTED

    monkeypatch.setattr(cd, "_check_and_restart", check)
    threads = [threading.Thread(target=cd.reload_after_switch, args=(home, state))
               for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert overlap == [1, 1, 1]


@pytest.mark.real_codex_daemon
def test_retry_marker_is_per_codex_home(monkeypatch, tmp_path):
    home, state = _pending_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(cd, "_check_and_restart", lambda codex_home: cd.SKIPPED_SESSIONS)
    cd.reload_after_switch(home, state)
    assert cd.read_pending(state, tmp_path / "other") is None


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
    (cd.SKIPPED_SESSIONS, "ccswap codex resume"),
    (cd.FAILED, "Couldn't restart"),
    (cd.UNKNOWN, "codex app-server daemon restart"),
])
def test_switch_reloads_the_server_after_writing_the_login(
    two_accounts, monkeypatch, capsys, outcome, text
):
    instance, home = two_accounts
    seen = []

    def reload(codex_home=None, state_dir=None):
        # The new login is on disk before the server is asked to reload it.
        seen.append((codex_home, json.loads((home / "auth.json").read_text())))
        assert state_dir == instance.backup_dir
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
                        lambda codex_home=None, state_dir=None: pytest.fail("caller reloads it"))

    result = instance.switch(json_output=True, reload_daemon=False)

    assert result["switched"] and result["daemon"] == cd.PENDING
    assert result["note"] == codex._codex_restart_hint(cd.PENDING)


def test_switch_to_the_active_account_finishes_a_skipped_reload(two_accounts, monkeypatch):
    instance, home = two_accounts
    monkeypatch.setattr(cd, "read_pending", lambda state, codex_home: {"since": 1})
    seen = []
    monkeypatch.setattr(cd, "reload_after_switch",
                        lambda codex_home=None, state_dir=None: seen.append(state_dir) or cd.RESTARTED)

    result = instance.switch_to("2", json_output=True)

    assert result["switched"] is False and result["daemon"] == cd.RESTARTED
    assert result["note"] == codex._codex_restart_hint(cd.RESTARTED)
    assert seen == [instance.backup_dir]


def test_already_active_switch_leaves_the_server_alone(two_accounts, monkeypatch):
    instance, _home = two_accounts
    monkeypatch.setattr(cd, "reload_after_switch",
                        lambda codex_home=None, state_dir=None: pytest.fail("no reload for a no-op"))

    result = instance.switch_to("2", json_output=True)

    assert result["switched"] is False
    assert "daemon" not in result


def test_auto_switch_reloads_after_releasing_its_lock(tmp_path, monkeypatch):
    switcher = FakeCodexSwitcher(tmp_path, (_account("1", 95, active=True), _account("2", 20)))
    events = []
    engine = CodexAutoSwitchEngine(switcher, AutoSwitchSettings(), events.append,
                                   clock=lambda: 1_000)
    reloads = []

    def reload(codex_home, state_dir):
        # The state lock is free again and the switch is already recorded.
        lock = engine._state_lock()
        assert lock.acquire(timeout=0)
        lock.release()
        assert json.loads(engine.state_path.read_text())["lastSwitchTo"] == "2"
        reloads.append((codex_home, state_dir))
        return cd.RESTARTED

    monkeypatch.setattr(cd, "reload_after_switch", reload)

    assert engine.tick() is TickOutcome.SWITCHED
    assert switcher.reload_daemon == [False]
    assert reloads == [(switcher.codex_home, switcher.backup_dir)]
    switch = next(e for e in events if e.kind == "switch")
    assert switch.warnings == [codex._codex_restart_hint(cd.RESTARTED)]


def test_auto_switch_tick_finishes_a_skipped_reload(tmp_path, monkeypatch):
    switcher = FakeCodexSwitcher(tmp_path, (_account("1", 20, active=True), _account("2", 20)))
    events = []
    engine = CodexAutoSwitchEngine(switcher, AutoSwitchSettings(), events.append,
                                   clock=lambda: 1_000)
    monkeypatch.setattr(cd, "retry_pending", lambda home, state: cd.RESTARTED)

    engine.tick()

    reload = [e for e in events if e.kind == "daemon-reload"]
    assert [(e.outcome, e.message) for e in reload] == [
        (cd.RESTARTED, codex._codex_restart_hint(cd.RESTARTED))]
    assert reload[0].to_json()["outcome"] == cd.RESTARTED


def test_dry_run_never_retries_a_reload(tmp_path, monkeypatch):
    switcher = FakeCodexSwitcher(tmp_path, (_account("1", 20, active=True),))
    engine = CodexAutoSwitchEngine(switcher, AutoSwitchSettings(), lambda e: None,
                                   clock=lambda: 1_000, dry_run=True)
    monkeypatch.setattr(cd, "retry_pending", lambda *a: pytest.fail("dry run"))
    engine.tick()


# --- finishing a pending reload from any command and from the TUI -------------


@pytest.fixture
def pending_root(tmp_path, monkeypatch):
    from ccswap import cli

    monkeypatch.setattr(cli.paths, "get_backup_root", lambda: tmp_path)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    calls = []
    monkeypatch.setattr(cli, "_spawn_codex_reload_retry", lambda: calls.append("spawn"))
    return cli, tmp_path, calls


def test_any_command_hands_a_pending_reload_to_a_detached_process(pending_root, capsys):
    cli, root, calls = pending_root
    cli._finish_pending_codex_reload(["list", "--json"])
    assert calls == []  # nothing pending: no process
    (root / cd.PENDING_FILENAME).write_text("{}")
    cli._finish_pending_codex_reload(["list", "--json"])
    assert calls == ["spawn"]
    assert capsys.readouterr() == ("", "")  # never waits on or prints the retry


def test_any_command_watches_this_codex_home(tmp_path, monkeypatch):
    from ccswap import cli

    monkeypatch.setattr(cli.paths, "get_backup_root", lambda: tmp_path)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    seen = []
    monkeypatch.setattr(cd, "spawn_watcher", lambda home, state: seen.append((home, state)))
    cli._spawn_codex_reload_retry()
    assert seen == [(tmp_path / "codex-home", tmp_path)]


@pytest.mark.real_codex_watcher
def test_watcher_is_detached_and_told_its_folders(monkeypatch, tmp_path):
    home, state = _pending_setup(monkeypatch, tmp_path)
    seen = []
    monkeypatch.setattr("subprocess.Popen", lambda cmd, **kw: seen.append((cmd, kw)))
    monkeypatch.setattr(cd.sys, "platform", "darwin")
    cd.spawn_watcher(home, state)
    assert seen == []  # nothing waiting
    cd._write_pending(state, home, 4242)
    cd.spawn_watcher(home, state)
    [(cmd, kw)] = seen
    assert cmd[:3] == [cd.sys.executable, "-P", "-c"]  # -P: not from cwd
    assert cmd[4:] == [str(home.resolve()), str(state.resolve())]
    assert kw["stdout"] == kw["stdin"] == subprocess.DEVNULL
    assert kw["start_new_session"] is True
    ran = []
    monkeypatch.setattr(cd, "finish_pending", lambda *a: ran.append(a))
    monkeypatch.setattr(cd.sys, "argv", ["-c", *cmd[4:]])
    exec(cmd[3], {})
    assert ran == [(home.resolve(), state.resolve())]

    def fail(*a, **kw):
        raise OSError

    monkeypatch.setattr("subprocess.Popen", fail)
    cd.spawn_watcher(home, state)  # the switch is written: never raises


@pytest.mark.parametrize("argv", [
    [], ["codex", "switch", "1"], ["codex", "auto"], ["codex", "resume"],
    ["codex", "--debug", "resume", "--last"], ["auto"], ["guard", "x"],
    ["tui"], ["--no-mouse"], ["watch"],
])
def test_commands_that_handle_it_themselves_skip_it(pending_root, argv):
    cli, root, calls = pending_root
    (root / cd.PENDING_FILENAME).write_text("{}")
    cli._finish_pending_codex_reload(argv)
    assert calls == []


def test_a_failing_retry_never_breaks_the_command(pending_root, monkeypatch):
    cli, root, _calls = pending_root
    (root / cd.PENDING_FILENAME).write_text("{}")
    monkeypatch.setattr(cli, "_spawn_codex_reload_retry",
                        lambda: (_ for _ in ()).throw(OSError()))
    cli._finish_pending_codex_reload(["list"])


def test_tui_retry_notifies_its_outcome(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from ccswap.tui.app import CswapApp

    sw = SimpleNamespace(codex_home=tmp_path / "h", backup_dir=tmp_path)
    notes = []
    app = SimpleNamespace(switchers={"codex": sw}, gettext=lambda s: s,
                          call_from_thread=lambda fn, *a, **kw: fn(*a, **kw),
                          notify=lambda msg, **kw: notes.append((msg, kw["severity"])))
    monkeypatch.setattr(cd, "retry_pending", lambda home, state: None)
    CswapApp._retry_codex_reload_work(app)
    assert notes == []
    monkeypatch.setattr(cd, "retry_pending", lambda home, state: cd.RESTARTED)
    CswapApp._retry_codex_reload_work(app)
    assert notes == [(codex._codex_restart_hint(cd.RESTARTED), "information")]


@pytest.mark.parametrize("daemon,severity", [
    (cd.SKIPPED_SESSIONS, "warning"), (cd.NO_CLI, "warning"), (cd.REMOTE_CONTROL, "warning"),
    (cd.RESTARTED, "information"), (None, "information"),
])
def test_tui_switch_notice_warns_when_the_server_kept_the_old_login(daemon, severity):
    from types import SimpleNamespace

    from ccswap.tui.app import CswapApp
    from ccswap.tui.data import ActionResult

    notes = []
    app = SimpleNamespace(busy=True, request_refresh=lambda: None, mask_accounts=False,
                          gettext=lambda s: s, NOTIFICATION_TIMEOUT=5,
                          notify=lambda msg, **kw: notes.append(kw))
    payload = {"switched": True, "to": {"number": 1, "email": "a@x.com"}, "note": "n"}
    if daemon:
        payload["daemon"] = daemon
    CswapApp._action_done(app, "Switch", ActionResult(True, "", payload), False)
    assert notes[0]["severity"] == severity
    assert notes[0]["timeout"] == (20 if severity == "warning" else 5)


# --- which account the running server holds -----------------------------------


def test_server_login_follows_the_server_not_the_switches(monkeypatch, tmp_path):
    home, state = _pending_setup(monkeypatch, tmp_path)
    assert cd.server_login(state, home) is None
    cd.remember_server_login(state, home, "2", "two@example.com")
    cd.remember_server_login(state, home, "1", "one@example.com")  # a second switch
    assert cd.server_login(state, home) == ("2", "two@example.com")
    assert cd.server_login(state, tmp_path / "other-home") is None

    monkeypatch.setattr(cd, "daemon_pid", lambda codex_home: 4343)  # restarted
    assert cd.server_login(state, home) is None
    cd.remember_server_login(state, home, "1", "one@example.com")
    assert cd.server_login(state, home) == ("1", "one@example.com")

    monkeypatch.setattr(cd, "daemon_pid", lambda codex_home: None)  # stopped
    assert cd.server_login(state, home) is None


@pytest.mark.parametrize("pending_pid,noted", [(4242, False), (None, False), (4141, True)])
def test_server_login_is_not_guessed_after_an_unrecorded_switch(
    monkeypatch, tmp_path, pending_pid, noted,
):
    """An older ccswap skipped this server's reload and left no record."""
    home, state = _pending_setup(monkeypatch, tmp_path)
    cd._write_pending(state, home, pending_pid)
    cd.remember_server_login(state, home, "2", "two@example.com")
    assert (cd.server_login(state, home) is not None) is noted


def test_switch_records_the_account_it_left(two_accounts, monkeypatch):
    instance, home = two_accounts
    monkeypatch.setattr(cd, "daemon_pid", lambda codex_home: 4242)
    instance.switch_to("1", json_output=True)
    assert cd.server_login(instance.backup_dir, home) == ("2", "two@example.com")


def test_urgent_accounts_are_read_again_sooner(two_accounts, monkeypatch):
    instance, _home = two_accounts
    clock, fetched = [1_800_000_000.0], []
    monkeypatch.setattr(codex.time, "time", lambda: clock[0])
    monkeypatch.setattr(codex, "fetch_codex_usage", lambda auth, base_url: fetched.append(
        auth["tokens"]["account_id"]) or {"weekly": {"pct": 90.0}})
    instance.accounts_snapshot()
    assert sorted(fetched) == ["account-one", "account-two"]
    clock[0] += 60
    instance.accounts_snapshot()
    assert len(fetched) == 2
    instance.accounts_snapshot(urgent=frozenset({"2"}))
    assert fetched[2:] == ["account-two"]


# --- finishing a reload the moment the blocking session exits -----------------


def _waiting_engine(monkeypatch, tmp_path, *, interval=30.0, **kwargs):
    switcher = FakeCodexSwitcher(tmp_path, (_account("1", 20, active=True),))
    events = []
    engine = CodexAutoSwitchEngine(
        switcher, AutoSwitchSettings(interval_seconds=interval), events.append, **kwargs)
    monkeypatch.setattr("ccswap.codex_daemon.SESSION_EXIT_POLL_S", 0.01)
    monkeypatch.setattr("ccswap.codex_daemon.EXIT_RETRY_S", 0.01)
    return engine, events


def _wait_until_reloaded(monkeypatch, engine, *, listings, outcomes, alive=lambda pid: False):
    """Run one wait; the reload that leaves nothing pending also ends it."""
    pending, retries = [True], []
    listings, outcomes = iter(listings), iter(outcomes)

    def retry(home, state, **_):
        outcome = next(outcomes)
        retries.append(outcome)
        if outcome == cd.RESTARTED:
            pending[0] = False
            engine.wake()
        return outcome

    monkeypatch.setattr(cd, "read_pending", lambda state, home: {} if pending[0] else None)
    monkeypatch.setattr(cd, "session_pids", lambda: next(listings))
    monkeypatch.setattr(cd, "process_alive", alive)
    monkeypatch.setattr(cd, "retry_pending", retry)
    engine._wait_for_next_tick()
    return retries


def test_reload_is_finished_as_soon_as_the_session_exits(monkeypatch, tmp_path):
    engine, events = _waiting_engine(monkeypatch, tmp_path)
    polls = iter([True, True, False])
    retries = _wait_until_reloaded(monkeypatch, engine, listings=[[500]],
                                   outcomes=[cd.RESTARTED], alive=lambda pid: next(polls))
    assert retries == [cd.RESTARTED]
    assert [e.kind for e in events] == ["daemon-reload"]


def test_wait_follows_a_session_opened_meanwhile(monkeypatch, tmp_path):
    engine, _ = _waiting_engine(monkeypatch, tmp_path)
    seen = []
    retries = _wait_until_reloaded(
        monkeypatch, engine, listings=[[500], [600]], outcomes=[None, cd.RESTARTED],
        alive=lambda pid: seen.append(pid) or False)
    assert seen == [500, 600] and retries == [None, cd.RESTARTED]


def test_wait_retries_while_the_server_drops_the_connection(monkeypatch, tmp_path):
    engine, _ = _waiting_engine(monkeypatch, tmp_path)
    retries = _wait_until_reloaded(monkeypatch, engine, listings=[[500], [], []],
                                   outcomes=[None, None, cd.RESTARTED])
    assert retries == [None, None, cd.RESTARTED]


def test_wait_gives_up_until_the_next_tick_when_something_else_blocks(monkeypatch, tmp_path):
    engine, _ = _waiting_engine(monkeypatch, tmp_path, interval=0.3)
    retries = _wait_until_reloaded(monkeypatch, engine, listings=[[500], [], [], [], []],
                                   outcomes=[None] * 4)
    assert retries == [None] * 4  # the exit, then EXIT_RETRIES


def test_wait_ends_with_the_interval_when_the_clock_lags(monkeypatch, tmp_path):
    """Windows can wake a wait a tick early; that must not add another retry."""
    engine, _ = _waiting_engine(monkeypatch, tmp_path, interval=0.3)
    clock = [0.0]

    def wait(seconds):
        clock[0] += seconds * 0.9
        return False

    monkeypatch.setattr("ccswap.codex_autoswitch.time.monotonic", lambda: clock[0])
    monkeypatch.setattr(engine._wake, "wait", wait)
    retries = _wait_until_reloaded(monkeypatch, engine, listings=[[500], [], [], [], []],
                                   outcomes=[None] * 4)
    assert retries == [None] * 4


@pytest.mark.parametrize("dry_run,pending", [(True, {}), (False, None)])
def test_wait_never_scans_without_a_reload_to_finish(monkeypatch, tmp_path, dry_run, pending):
    engine, _ = _waiting_engine(monkeypatch, tmp_path, interval=0.01, dry_run=dry_run)
    monkeypatch.setattr(cd, "read_pending", lambda state, home: pending)
    monkeypatch.setattr(cd, "session_pids", lambda: pytest.fail("scanned"))
    engine._wait_for_next_tick()


@pytest.mark.skipif(os.name == "nt", reason="os.kill(pid, 0) is POSIX only")
def test_process_alive_follows_a_real_process():
    child = subprocess.Popen(["sleep", "30"])
    try:
        assert cd.process_alive(child.pid) is True
    finally:
        child.kill()
        child.wait()
    assert cd.process_alive(child.pid) is False


# --- ccswap codex resume ------------------------------------------------------


@pytest.mark.real_codex_daemon
def test_launch_finishes_a_waiting_reload(monkeypatch, tmp_path):
    home, state = _pending_setup(monkeypatch, tmp_path)
    cd._write_pending(state, home, 4242)
    monkeypatch.setattr(cd, "sessions_running", lambda: False)
    monkeypatch.setattr(cd, "_check_and_restart", lambda codex_home: cd.RESTARTED)
    assert cd.prepare_launch(home, state, "1") == cd.RESTARTED
    assert cd.read_pending(state, home) is None
    monkeypatch.setattr(cd, "_check_and_restart", lambda codex_home: pytest.fail("done"))
    assert cd.prepare_launch(home, state, "1") is None


@pytest.mark.real_codex_daemon
def test_launch_says_why_the_server_stays_put(monkeypatch, tmp_path):
    home, state = _pending_setup(monkeypatch, tmp_path)
    cd._write_pending(state, home, 4242)
    monkeypatch.setattr(cd, "sessions_running", lambda: True)
    monkeypatch.setattr(cd, "session_pids", lambda: [500])
    monkeypatch.setattr(cd.time, "sleep", lambda s: pytest.fail("waited for an open session"))
    monkeypatch.setattr(cd, "_check_and_restart", lambda codex_home: cd.SKIPPED_SESSIONS)
    assert cd.prepare_launch(home, state, "1") == cd.SKIPPED_SESSIONS


@pytest.mark.real_codex_daemon
@pytest.mark.parametrize("busy,outcome", [(3, cd.RESTARTED), (99, cd.SKIPPED_SESSIONS)])
def test_launch_waits_for_a_closed_sessions_connection(monkeypatch, tmp_path, busy, outcome):
    home, state = _pending_setup(monkeypatch, tmp_path)
    cd._write_pending(state, home, 4242)
    monkeypatch.setattr(cd, "session_pids", lambda: [])
    monkeypatch.setattr(cd, "_LAUNCH_RETRY_S", 0)
    checks = []

    def check(codex_home):
        checks.append(1)
        return cd.SKIPPED_SESSIONS if len(checks) <= busy else cd.RESTARTED

    monkeypatch.setattr(cd, "_check_and_restart", check)
    assert cd.prepare_launch(home, state, "1") == outcome
    assert len(checks) == (4 if outcome == cd.RESTARTED else 2 + cd._LAUNCH_RETRIES)


@pytest.mark.real_codex_daemon
@pytest.mark.parametrize("selected,outcome", [("1", cd.RESTARTED), ("2", None), (None, None)])
def test_launch_moves_a_server_known_to_hold_another_account(
    monkeypatch, tmp_path, selected, outcome,
):
    home, state = _pending_setup(monkeypatch, tmp_path)  # nothing pending
    monkeypatch.setattr(cd, "server_login", lambda state, home: ("2", "2@example.com"))
    monkeypatch.setattr(cd, "_check_and_restart", lambda codex_home: cd.RESTARTED)
    assert cd.prepare_launch(home, state, selected) == outcome


@pytest.mark.real_codex_daemon
def test_launch_waits_for_a_restart_already_under_way(monkeypatch, tmp_path):
    home, state = _pending_setup(monkeypatch, tmp_path)
    cd._write_pending(state, home, 4242)
    monkeypatch.setattr(cd, "_check_and_restart", lambda codex_home: pytest.fail("twice"))
    lock = cd._reload_lock(state)
    assert lock.acquire(timeout=1)

    def finish():
        cd._pending_path(state).unlink()
        lock.release()

    timer = threading.Timer(0.2, finish)
    timer.start()
    try:
        assert cd.prepare_launch(home, state, "1") is None
    finally:
        timer.join()


@pytest.fixture
def resume(monkeypatch, tmp_path):
    from ccswap import cli, codex_binary

    seen = {"prepared": 0, "exec": None}
    monkeypatch.setattr(cli.sys, "platform", "darwin")
    monkeypatch.setattr(codex_binary, "resolve_codex_binary", lambda env: ["/x/codex"])
    monkeypatch.setattr(cli, "CodexAccountSwitcher", lambda: SimpleNamespace(
        codex_home=tmp_path, backup_dir=tmp_path, current_account_number=lambda: "1"))
    monkeypatch.setattr(cli.os, "execv", lambda path, argv: seen.update(exec=argv))

    def run(outcome, *args, before=()):
        def prepare(home, state, selected):
            assert seen["exec"] is None and selected == "1"  # before Codex starts
            seen["prepared"] += 1
            return outcome

        monkeypatch.setattr(cd, "prepare_launch", prepare)
        cli._codex_command([*before, "resume", *args])
        return seen

    return run


@pytest.mark.parametrize("outcome,says", [
    (None, ""), (cd.NOT_RUNNING, ""), (cd.RESTARTED, "Restarted Codex"),
    (cd.SKIPPED_SESSIONS, "Codex is running"), (cd.FAILED, "Couldn't restart"),
])
def test_resume_prepares_the_server_then_becomes_codex(resume, capsys, outcome, says):
    seen = resume(outcome, "--last", "--help")
    assert seen == {"prepared": 1, "exec": ["/x/codex", "resume", "--last", "--help"]}
    out, err = capsys.readouterr()
    assert out == "" and (says in err if says else err == "")


def test_resume_without_the_shared_server_leaves_it_alone(resume):
    assert resume(cd.RESTARTED, "--no-daemon")["prepared"] == 0


def test_resume_after_an_option(resume):
    seen = resume(None, "--last", before=["--debug"])
    assert seen == {"prepared": 1, "exec": ["/x/codex", "resume", "--last"]}


# --- watching after a manual switch -------------------------------------------


def _watched(monkeypatch):
    seen = []
    monkeypatch.setattr(cd, "spawn_watcher", lambda home, state: seen.append((home, state)))
    return seen


def test_manual_switch_leaves_a_watcher(two_accounts, monkeypatch):
    instance, home = two_accounts
    watched = _watched(monkeypatch)
    instance.switch_to("1", json_output=True)
    assert watched == [(home, instance.backup_dir)]

    instance.switch_to("1", json_output=True)  # already active, nothing waiting
    assert len(watched) == 1
    cd._write_pending(instance.backup_dir, home, 4242)
    instance.switch_to("1", json_output=True)
    assert len(watched) == 2

    instance.switch_to("2", json_output=True, reload_daemon=False)  # the caller's job
    assert len(watched) == 2


def _watch(monkeypatch, tmp_path, *, listings, outcomes, alive=lambda pid: False):
    """Run the detached watcher; returns its waits and its retries."""
    home, state = _pending_setup(monkeypatch, tmp_path)
    cd._write_pending(state, home, 4242)
    waits, retries = [], []
    listings, outcomes = iter(listings), iter(outcomes)

    def retry(home, state):
        retries.append(next(outcomes))
        if retries[-1] == cd.RESTARTED:
            cd._pending_path(state).unlink()
        return retries[-1]

    monkeypatch.setattr(cd.time, "sleep", waits.append)
    monkeypatch.setattr(cd, "session_pids", lambda: next(listings))
    monkeypatch.setattr(cd, "process_alive", alive)
    monkeypatch.setattr(cd, "retry_pending", retry)
    cd.finish_pending(home, state)
    return waits, retries


def test_watcher_restarts_once_the_session_exits(monkeypatch, tmp_path):
    polls = iter([True, True, False])
    waits, retries = _watch(monkeypatch, tmp_path, listings=[[500]],
                            outcomes=[cd.RESTARTED], alive=lambda pid: next(polls))
    assert waits == [cd.SESSION_EXIT_POLL_S] * 3 and retries == [cd.RESTARTED]


def test_watcher_slows_down_when_something_unseen_blocks(monkeypatch, tmp_path):
    waits, retries = _watch(monkeypatch, tmp_path, listings=[[]] * 4 + [None],
                            outcomes=[None] * 4 + [cd.RESTARTED])
    assert waits == [cd.EXIT_RETRY_S] * cd.EXIT_RETRIES + [cd.BLOCKED_RETRY_S] * 2
    assert len(retries) == 5


def test_watcher_lists_sessions_again_in_case_a_pid_was_reused(monkeypatch, tmp_path):
    monkeypatch.setattr(cd, "SESSION_RELIST_S", 0)
    _waits, retries = _watch(monkeypatch, tmp_path, listings=[[500], [500], []],
                             outcomes=[cd.RESTARTED], alive=lambda pid: True)
    assert retries == [cd.RESTARTED]


def test_watcher_ends_when_the_reload_is_finished_elsewhere(monkeypatch, tmp_path):
    state = tmp_path / "state"

    def alive(pid):
        cd._pending_path(state).unlink()
        return True

    waits, retries = _watch(monkeypatch, tmp_path, listings=[[500]], outcomes=[], alive=alive)
    assert len(waits) == 2 and retries == []


def test_only_one_watcher_runs(monkeypatch, tmp_path):
    from ccswap.locking import FileLock

    home, state = _pending_setup(monkeypatch, tmp_path)
    cd._write_pending(state, home, 4242)
    monkeypatch.setattr(cd, "_WATCH_LOCK_WAIT_S", 0)
    monkeypatch.setattr(cd, "watch_pending", lambda *a, **kw: pytest.fail("a second watcher"))
    with FileLock(state / cd._WATCH_LOCK_FILENAME):
        cd.finish_pending(home, state)


def test_engine_notices_a_reload_queued_while_it_sleeps(monkeypatch, tmp_path):
    engine, events = _waiting_engine(monkeypatch, tmp_path)
    monkeypatch.setattr("ccswap.codex_autoswitch.PENDING_POLL_S", 0.01)
    markers = iter([None, None])  # a manual switch lands after two looks
    done = []
    monkeypatch.setattr(cd, "read_pending",
                        lambda state, home: next(markers, None if done else {}))
    monkeypatch.setattr(cd, "session_pids", lambda: [500])
    monkeypatch.setattr(cd, "process_alive", lambda pid: False)

    def retry(home, state):
        done.append(1)
        engine.wake()
        return cd.RESTARTED

    monkeypatch.setattr(cd, "retry_pending", retry)
    engine._wait_for_next_tick()
    assert [e.kind for e in events] == ["daemon-reload"]


def test_retry_after_exit_allows_for_a_slow_disconnect(monkeypatch, tmp_path):
    home, state = _pending_setup(monkeypatch, tmp_path)
    cd._write_pending(state, home, 4242)
    monkeypatch.setattr(cd, "EXIT_RETRY_S", 0)
    monkeypatch.setattr(cd, "session_pids", lambda: [])
    outcomes = iter([None, None, cd.RESTARTED])
    monkeypatch.setattr(cd, "retry_pending", lambda home, state: next(outcomes))
    assert cd.retry_after_exit(home, state) == cd.RESTARTED
    calls = []
    monkeypatch.setattr(cd, "retry_pending", lambda home, state: calls.append(1))
    monkeypatch.setattr(cd, "session_pids", lambda: [600])  # another one is open
    assert cd.retry_after_exit(home, state) is None and len(calls) == 1
