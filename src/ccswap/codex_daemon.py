"""Reload Codex's shared background server after an account switch.

Since 0.17x, ``codex`` sessions attach to a long-lived app server
(``codex app-server --managed-daemon``) instead of running their own. That
server reads ``$CODEX_HOME/auth.json`` once at startup and keeps the login in
memory, so replacing the file switches nothing for new sessions: they connect
to the same server and keep using the previous account (and its usage).

After a switch, :func:`reload_after_switch` restarts that server, unless a
Codex session is running, because restarting it interrupts their work. A
"session" is any ``codex`` process other than the server's own, or any client
attached to the server's control socket (ChatGPT.app's Codex talks to it
directly). With Codex remote control on, sessions can run inside the server
unseen, so it is left alone. Whatever cannot be told counts as "a session is
running": the restart is skipped and the hint says how to do it by hand.

A restart skipped for running sessions is remembered in ccswap's folder and
retried by :func:`retry_pending` as soon as they are gone, unless the server
was restarted some other way meanwhile. Who watches for that: the auto-switch
engine and the menu bar for their own switches, and after any other switch a
small detached process (:func:`spawn_watcher`). ``ccswap codex resume``
finishes it before launching Codex (:func:`prepare_launch`).

Platforms: macOS and Linux (``pgrep``, ``ps`` and ``lsof`` must be present).
On Windows the outcome is always "unknown" and the restart is left to the user.

``codex app-server daemon restart`` detaches the new server itself (its own
session, stdin/stdout on /dev/null, stderr to its log, reparented to init;
checked against Codex 0.179 and 0.180), so the call returns in about a
second and the server outlives ccswap. It does start it with the caller's
environment, which every Codex session then runs its tools under. So the
restart reuses the running server's own environment rather than ccswap's (a
menu bar or launchd agent has a bare PATH; a dev shell may carry a
virtualenv). If that environment cannot be read, the restart is skipped.

The checks and the restart are not atomic: a session started in the second
between them attaches to the old server and is cut off by the restart.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

from ccswap import spawn
from ccswap.fsutil import read_json_dict

logger = logging.getLogger(__name__)

RESTART_COMMAND = "codex app-server daemon restart"
RESUME_COMMAND = "ccswap codex resume"  # finishes a skipped restart, then resumes

# Outcomes recorded on a switch result as ``"daemon"``.
RESTARTED = "restarted"        # server restarted; new sessions use the new login
SKIPPED_SESSIONS = "skipped-sessions"  # a session is running; server left alone
NOT_RUNNING = "not-running"    # no shared server; the next launch reads auth.json
UNKNOWN = "unknown"            # couldn't tell; server left alone
NO_CLI = "no-cli"              # a server may be running, but no codex command to restart it
FAILED = "failed"              # restart attempted and did not succeed
PENDING = "pending"            # the caller reloads it later (the menu bar, off its main thread)
REMOTE_CONTROL = "skipped-remote-control"  # remote control is on; its sessions can't be seen

# Bounded so `ccswap codex switch --json` (worst case ~50s: the reload lock,
# then 5 + 4x3 + 3 for the checks and 20 for the restart, if every step hangs)
# stays inside the mod's and Raycast's 60s budget; a healthy reload takes
# about a second.
_VERSION_TIMEOUT_S = 5
_RESTART_TIMEOUT_S = 20
_SCAN_TIMEOUT_S = 3

# A skipped reload is retried later (autoswitch ticks, the menu bar) once the
# sessions are gone. The marker lives in ccswap's own folder, not Codex's.
PENDING_FILENAME = "codex-daemon-reload.json"
_LOCK_FILENAME = ".codex-daemon-reload.lock"
# Which account the running server holds, kept for as long as that server runs.
SERVER_LOGIN_FILENAME = "codex-server-login.json"
_SWITCH_LOCK_WAIT_S = 10
_LAUNCH_LOCK_WAIT_S = 30  # a launch lets a restart already under way finish
_LAUNCH_RETRIES = 4
_LAUNCH_RETRY_S = 0.5
_PENDING_MAX_AGE_S = 24 * 3600  # give up on a retry nobody could finish

# While a reload waits for Codex sessions to end, how often to look whether
# they have (one syscall per session and one file read), and how often to list
# them afresh in case a pid was reused.
SESSION_EXIT_POLL_S = 0.25
SESSION_RELIST_S = 60
# Once they have, how often to try again if the reload is still blocked: the
# server may take a moment to drop their connection.
EXIT_RETRIES = 3
EXIT_RETRY_S = 1.0
# After that something unseen holds it (another app on the server's socket).
BLOCKED_RETRY_S = 30
_WATCH_LOCK_FILENAME = ".codex-daemon-watch.lock"
_WATCH_LOCK_WAIT_S = 2  # outlasts a watcher that is just finishing


def _control_socket(codex_home: Path) -> Path:
    return codex_home / "app-server-control" / "app-server-control.sock"


def _managed_binary(codex_home: Path) -> str | None:
    managed = codex_home / "packages" / "app-server-daemon" / "current" / "bin" / "codex"
    return str(managed) if managed.is_file() and os.access(managed, os.X_OK) else None


def _codex_binary(codex_home: Path) -> str | None:
    """The Codex CLI to drive the server with.

    Prefer the copy Codex installs for its managed server: it is the one that
    runs it, so it knows the ``daemon`` commands even when an older ``codex``
    comes first on PATH (and launchd's PATH lacks ``~/.local/bin``).
    """
    return _managed_binary(codex_home) or shutil.which("codex")


def _last_json(text: str) -> dict | None:
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None


def _run(args: list[str], **kwargs) -> subprocess.CompletedProcess:
    """Run a scan tool with text output that can't fail to decode (a
    process's arguments can hold any bytes). Through :func:`spawn.run`: these
    run on every retry tick, and a plain fork can print malloc warnings past
    ``capture_output`` on macOS."""
    return spawn.run(args, capture_output=True, text=True, errors="replace", **kwargs)


def daemon_running(binary: str, codex_home: Path | None = None) -> bool | None:
    """Whether this Codex home's shared server is running; ``None`` if unknown.

    ``False`` only for the two answers that mean "no server": a CLI without the
    ``daemon`` subcommand (when no control socket exists either), and a control
    socket nothing is listening on.
    """
    try:
        completed = spawn.run(
            [binary, "app-server", "daemon", "version"],
            capture_output=True, text=True, errors="replace", timeout=_VERSION_TIMEOUT_S,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        logger.debug("codex daemon version failed: %s", exc)
        return None
    payload = _last_json(completed.stdout or "")
    if payload is not None:
        status = payload.get("status")
        if status == "running":
            return True
        return False if status in ("stopped", "not_running", "notRunning") else None
    stderr = completed.stderr or ""
    if completed.returncode != 0 and "unrecognized subcommand" in stderr:
        # This CLI predates the shared server; a control socket means another
        # install may run one anyway.
        socket_exists = codex_home is not None and os.path.lexists(_control_socket(codex_home))
        return None if socket_exists else False
    if completed.returncode != 0 and "failed to connect" in stderr and (
        "No such file or directory" in stderr or "Connection refused" in stderr
    ):
        return False  # no socket, or a stale one with no listener
    return None


def _is_daemon_argv(argv: list[str]) -> bool:
    """The shared server's own processes (``codex app-server daemon ...`` and
    ``codex app-server ... --managed-daemon``), which are not sessions."""
    if argv[1:2] != ["app-server"]:
        return False
    return argv[2:3] == ["daemon"] or "--managed-daemon" in argv[2:]


def _process_argv(pid: int) -> list[str] | None:
    """A process's exact arguments, or ``None`` when they can't be read."""
    try:
        if sys.platform == "darwin":
            from ccswap.process_detection import (
                CTL_KERN, KERN_PROCARGS2, _codex_macos_sysctl,
            )
            import ctypes

            data = _codex_macos_sysctl((CTL_KERN, KERN_PROCARGS2, pid))
            if len(data) < 4:
                return None
            argc = ctypes.c_int32.from_buffer_copy(data).value
            end = data.find(b"\0", 4)
            if argc <= 0 or end < 0:
                return None
            pos = end
            while pos < len(data) and data[pos] == 0:  # exec path padding
                pos += 1
            args = data[pos:].split(b"\0")[:argc]
            if len(args) < argc:
                return None
        elif sys.platform.startswith("linux"):
            args = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")[:-1]
        else:
            return None
    except (OSError, ValueError):
        return None
    return [a.decode("utf-8", "replace") for a in args] or None


_EXECUTABLE = re.compile(r"(?:^|/)codex(?= |$)")


def _is_daemon_process(command: str) -> bool:
    """:func:`_is_daemon_argv` for a ``ps`` line, when the exact arguments
    can't be read. ``ps`` joins them with spaces, so this is a best guess: the
    executable is taken to be the first path ending in ``codex``.
    """
    found = _EXECUTABLE.search(command)
    if found is None:
        return False
    rest = command[found.end():].split()
    if rest[:1] != ["app-server"]:
        return False
    return rest[1:2] == ["daemon"] or "--managed-daemon" in rest


def sessions_running() -> bool | None:
    """Whether any Codex session is alive; see :func:`session_pids`."""
    pids = session_pids()
    return None if pids is None else bool(pids)


def session_pids() -> list[int] | None:
    """Every live Codex process other than the shared server.

    Anything named ``codex`` counts (the TUI, ``codex exec``, a ``proxy``
    client, ChatGPT.app's bundled ``codex``, ``--no-daemon`` sessions) except
    the server's own processes. ``None`` when the process table can't be read.
    """
    if sys.platform == "win32":
        return None  # tasklist has no command lines to tell the server apart
    try:
        # Only this user's: another user's Codex can't use this server.
        found = _run(["pgrep", "-x", "-u", str(os.getuid()), "codex"],
                     timeout=_SCAN_TIMEOUT_S)
        if found.returncode == 1:
            return []
        if found.returncode != 0:
            return None
        pids = [pid for pid in found.stdout.split() if pid.isdigit()]
        if not pids:
            return []
        listed = _run(["ps", "-o", "pid=,stat=,args=", "-p", ",".join(pids)],
                      timeout=_SCAN_TIMEOUT_S)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        logger.debug("Codex session scan failed: %s", exc)
        return None
    if listed.returncode != 0 and not (listed.stdout or "").strip():
        return None  # ps failed (or every pid just exited): can't tell, so don't restart
    sessions = []
    for line in (listed.stdout or "").splitlines():
        fields = line.split(None, 2)
        if len(fields) < 2 or not fields[0].isdigit():
            continue
        pid, stat, command = fields[0], fields[1], (fields[2] if len(fields) > 2 else "")
        if stat.startswith("Z"):
            continue  # exited, not yet reaped (e.g. the server just replaced)
        argv = _process_argv(int(pid))
        daemon = _is_daemon_argv(argv) if argv else _is_daemon_process(command)
        if not daemon:
            sessions.append(int(pid))
    return sessions


def process_alive(pid: int) -> bool:
    """One cheap syscall, for watching a session between scans. POSIX only:
    ``os.kill(pid, 0)`` would end the process on Windows."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def daemon_pid(codex_home: Path) -> int | None:
    """The running server's pid from Codex's pid file, checked against ``ps``."""
    try:
        record = json.loads(
            (codex_home / "app-server-daemon" / "daemon.pid").read_text(encoding="utf-8")
        )
        pid = record.get("pid") if isinstance(record, dict) else None
        if type(pid) is not int or pid <= 0:
            return None
        listed = _run(["ps", "-o", "args=", "-p", str(pid)], timeout=_SCAN_TIMEOUT_S)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return pid if "--managed-daemon" in (listed.stdout or "").split() else None


_LSOF_SUFFIX = re.compile(r" type=\S+.*$")


def clients_connected(codex_home: Path, pid: int) -> bool | None:
    """Whether anything is attached to the server's control socket.

    Each accepted connection shows up in ``lsof`` under the socket's path, so
    more than the listener means a client. ``None`` when that can't be read.
    """
    try:
        target = os.path.realpath(_control_socket(codex_home))
        listed = _run(["lsof", "-a", "-U", "-p", str(pid), "-F", "n"],
                      timeout=_SCAN_TIMEOUT_S)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        # Includes a missing lsof: without it a client not named codex (an
        # editor integration, a wrapper) would go unseen, so it is unknown.
        logger.debug("Codex client scan failed: %s", exc)
        return None
    if listed.returncode != 0:
        return None
    # Linux lsof appends " type=STREAM" (and sometimes more) to the name.
    names = [_LSOF_SUFFIX.sub("", line[1:])
             for line in (listed.stdout or "").splitlines() if line.startswith("n")]
    on_socket = sum(1 for name in names if os.path.realpath(name) == target)
    if on_socket == 0:
        return None  # not even the listener: this isn't the server we think
    return on_socket > 1


def remote_control_enabled(codex_home: Path) -> bool | None:
    """Whether the server takes sessions over Codex remote control.

    Those run inside the server with no local process or socket client, so
    nothing here can see them. ``None`` when the settings can't be read.
    """
    path = codex_home / "app-server-daemon" / "settings.json"
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return None
    if not isinstance(settings, dict):
        return None
    return settings.get("remoteControlEnabled") is True


def _process_environment(pid: int) -> dict[str, str] | None:
    try:
        if sys.platform == "darwin":
            from ccswap.process_detection import (
                CTL_KERN, KERN_PROCARGS2, _codex_macos_environment, _codex_macos_sysctl,
            )

            block, _tail = _codex_macos_environment(
                _codex_macos_sysctl((CTL_KERN, KERN_PROCARGS2, pid))
            )
        elif sys.platform.startswith("linux"):
            block = Path(f"/proc/{pid}/environ").read_bytes()
        else:
            return None
    except (OSError, ValueError):
        return None
    env = {}
    for item in block.split(b"\0"):
        key, sep, value = item.partition(b"=")
        if not sep or not key:
            continue
        try:
            env[key.decode()] = value.decode()
        except UnicodeDecodeError:
            return None
    return env if "HOME" in env and "PATH" in env else None


def _codex_helper_dir(entry: str) -> bool:
    """A PATH entry Codex prepends itself on every start.

    ``.../tmp/arg0*/codex-arg0*`` (its arg0 dispatch links, per process) and
    ``.../packages/<pkg>/releases/<version>/codex-path`` (bundled tools such as
    rg). Matched under any root: the standalone install lives under
    ``~/.codex`` even when CODEX_HOME points elsewhere. Anything else, e.g.
    ``~/.codex/bin``, is the user's.
    """
    parts = Path(entry).parts
    if len(parts) >= 3 and parts[-3] == "tmp" and parts[-2].startswith("arg0") \
            and parts[-1].startswith("codex-arg0"):
        return True
    return (len(parts) >= 5 and parts[-5] == "packages" and parts[-3] == "releases"
            and parts[-1] == "codex-path")


def _restart_environment(codex_home: Path, pid: int) -> dict[str, str] | None:
    """The running server's environment, minus what Codex itself prepends."""
    env = _process_environment(pid)
    if env is None:
        return None
    # Drop Codex's own helper dirs (and repeats) so restarts don't pile up entries.
    kept: list[str] = []
    for entry in env["PATH"].split(os.pathsep):
        if entry and entry not in kept and not _codex_helper_dir(entry):
            kept.append(entry)
    env["PATH"] = os.pathsep.join(kept)
    # Codex's own switches (e.g. remote control) are re-derived on restart.
    for key in [key for key in env if key.startswith("CODEX_INTERNAL_")]:
        del env[key]
    if "CODEX_HOME" in os.environ or "CODEX_HOME" in env:
        env["CODEX_HOME"] = str(codex_home)  # address the same server, absolute
    cwd = _process_cwd(pid)
    if cwd is not None:
        env["PWD"] = cwd
    return env


def _process_cwd(pid: int) -> str | None:
    """The process's real working directory, if it still exists."""
    try:
        if sys.platform.startswith("linux"):
            cwd = os.readlink(f"/proc/{pid}/cwd")
        else:
            listed = _run(["lsof", "-a", "-d", "cwd", "-p", str(pid), "-F", "n"],
                          timeout=_SCAN_TIMEOUT_S)
            names = [line[1:] for line in (listed.stdout or "").splitlines()
                     if line.startswith("n")]
            cwd = names[0] if listed.returncode == 0 and names else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return cwd if cwd and os.path.isdir(cwd) else None


def restart_daemon(binary: str, env: dict[str, str]) -> bool:
    # Start it where the old one ran (its PWD is that directory, see
    # _restart_environment), so its working directory and PWD agree.
    # (Only passed when usable: any ``cwd`` sends spawn.run down the fork path.)
    cwd = env.get("PWD")
    extra = {"cwd": cwd} if cwd and os.path.isdir(cwd) else {}
    try:
        completed = spawn.run(
            [binary, "app-server", "daemon", "restart"],
            capture_output=True, text=True, errors="replace",
            timeout=_RESTART_TIMEOUT_S, env=env, **extra,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        logger.debug("codex daemon restart failed: %s", exc)
        return False
    payload = _last_json(completed.stdout or "")
    return completed.returncode == 0 and (payload or {}).get("status") == "restarted"


def _check_and_restart(codex_home: Path) -> str:
    binary = _codex_binary(codex_home)
    if binary is None:
        # No CLI to ask; a control socket means a server may still be there.
        return NO_CLI if os.path.lexists(_control_socket(codex_home)) else NOT_RUNNING
    running = daemon_running(binary, codex_home)
    if running is False:
        return NOT_RUNNING
    if running is None:
        return UNKNOWN
    remote = remote_control_enabled(codex_home)
    if remote is None:
        return UNKNOWN
    if remote:
        return REMOTE_CONTROL
    sessions = sessions_running()
    if sessions is None:
        return UNKNOWN
    if sessions:
        return SKIPPED_SESSIONS
    pid = daemon_pid(codex_home)
    if pid is None:
        return UNKNOWN
    clients = clients_connected(codex_home, pid)
    if clients is None:
        return UNKNOWN
    if clients:
        return SKIPPED_SESSIONS
    env = _restart_environment(codex_home, pid)
    if env is None:
        return UNKNOWN
    return RESTARTED if restart_daemon(binary, env) else FAILED


def _pending_path(state_dir: Path) -> Path:
    return Path(state_dir) / PENDING_FILENAME


def _home_key(codex_home: Path) -> str:
    return str(Path(codex_home).expanduser().resolve())


def read_pending(state_dir: Path, codex_home: Path) -> dict | None:
    """The retry marker for this Codex home, if a skipped reload is waiting."""
    path = _pending_path(state_dir)
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        return None
    except ValueError:
        record = None
    since = record.get("since") if isinstance(record, dict) else None
    if not isinstance(since, (int, float)) or time.time() - since > _PENDING_MAX_AGE_S:
        path.unlink(missing_ok=True)  # unreadable or given up on: stop checking it
        return None
    if record.get("codexHome") != _home_key(codex_home):
        return None
    return record


def _write_pending(state_dir: Path, codex_home: Path, pid: int | None) -> None:
    from ccswap.settings import atomic_write_json

    atomic_write_json(_pending_path(state_dir), {
        "codexHome": _home_key(codex_home),
        "daemonPid": pid,
        "since": time.time(),
    })


def _record_pending(state_dir: Path, codex_home: Path, outcome: str,
                    previous: dict | None = None, started: float | None = None) -> None:
    """Remember or forget a skipped reload. Call with the reload lock held.

    ``previous`` is the marker a retry is working on: skipped again, it keeps
    its time and server, so the one-day limit counts from the switch.
    """
    path = _pending_path(state_dir)
    try:
        if outcome == SKIPPED_SESSIONS:
            if previous is not None:
                return
            _write_pending(state_dir, codex_home, daemon_pid(codex_home))
        elif outcome in (RESTARTED, NOT_RUNNING, NO_CLI, REMOTE_CONTROL, FAILED):
            if started is not None:
                current = read_pending(state_dir, codex_home)
                if current is not None and current["since"] > started:
                    return  # a switch that timed out on the lock queued a newer reload
            # Done, nothing to reload, or nothing a retry could change (a
            # failed restart is reported once, not retried every minute).
            path.unlink(missing_ok=True)
    except OSError as exc:
        logger.debug("Codex reload marker not updated: %s", exc)


def remember_server_login(
    state_dir: Path, codex_home: Path, number: str, email: str,
) -> None:
    """Note which account the running server holds, as a switch replaces its login.

    Call with the account being switched away from. The server read that login
    when it started, unless a record for this same server already names an
    earlier one. A restarted server has a new pid, which voids the record, so
    nothing has to clear it. Nothing is noted when an earlier switch already
    skipped this server's reload without leaving a record (an older ccswap):
    which account it holds is then unknown. Never raises: the switch is
    already written.
    """
    from ccswap.settings import atomic_write_json

    try:
        pid = daemon_pid(codex_home)
        if pid is None:
            return
        path = Path(state_dir) / SERVER_LOGIN_FILENAME
        record = read_json_dict(path)
        if record.get("codexHome") == _home_key(codex_home) and record.get("daemonPid") == pid:
            return
        pending = read_pending(state_dir, codex_home)
        if pending is not None and pending.get("daemonPid") in (None, pid):
            return
        atomic_write_json(path, {
            "codexHome": _home_key(codex_home), "daemonPid": pid,
            "number": str(number), "email": email,
        })
    except Exception:
        logger.debug("Codex server login not recorded", exc_info=True)


def server_login(state_dir: Path, codex_home: Path) -> tuple[str, str] | None:
    """``(number, email)`` of the account the running server started with, when
    a switch has happened since. ``None``: no such server, or nothing noted.
    Cheap in that case: one file read."""
    try:
        record = read_json_dict(Path(state_dir) / SERVER_LOGIN_FILENAME)
        number, email = record.get("number"), record.get("email")
        if (not isinstance(number, str) or not isinstance(email, str)
                or record.get("codexHome") != _home_key(codex_home)
                or record.get("daemonPid") != daemon_pid(codex_home)):
            return None
        return number, email
    except Exception:
        logger.debug("Codex server login not read", exc_info=True)
        return None


def prepare_launch(codex_home: Path, state_dir: Path, selected: str | None) -> str | None:
    """Get the server onto the ``selected`` account before Codex is launched.

    Finishes a reload that is still waiting, and starts one when the server is
    known to hold another account. Returns the outcome, or ``None`` when there
    was nothing to do or another ccswap process had just done it. Never raises.
    """
    try:
        def stale() -> bool:
            login = server_login(state_dir, codex_home)
            return (read_pending(state_dir, codex_home) is not None
                    or (login is not None and selected is not None and login[0] != selected))

        if not stale():
            return None
        outcome = retry_pending(codex_home, state_dir, wait_s=_LAUNCH_LOCK_WAIT_S)
        if outcome is not None or not stale():
            return outcome
        outcome = reload_after_switch(codex_home, state_dir)
        for _ in range(_LAUNCH_RETRIES):
            # Codex was just quit: its server may take a moment to drop the
            # connection. With a session really open there is nothing to wait for.
            if outcome != SKIPPED_SESSIONS or session_pids() != []:
                break
            time.sleep(_LAUNCH_RETRY_S)
            outcome = reload_after_switch(codex_home, state_dir)
        return outcome
    except Exception:
        logger.debug("Codex launch check failed", exc_info=True)
        return UNKNOWN


def _reload_lock(state_dir: Path):
    from ccswap.locking import FileLock

    return FileLock(Path(state_dir) / _LOCK_FILENAME)


def reload_after_switch(codex_home: Path, state_dir: Path | None = None) -> str:
    """Restart the shared server so it loads the new login, unless that would
    interrupt a running session. Returns one of the outcome constants; never
    raises, since the switch it follows has already been written.

    With ``state_dir`` (ccswap's folder), reloads are serialised and a reload
    skipped for running sessions is remembered for :func:`retry_pending`.
    """
    lock = None
    try:
        codex_home = Path(_home_key(codex_home))  # a relative home must not follow cwd
        if state_dir is not None:
            lock = _reload_lock(state_dir)
            if not lock.acquire(timeout=_SWITCH_LOCK_WAIT_S):
                lock = None
                # A retry is mid-restart and may load the old login: queue
                # another. No pid, so the retry can't mistake its own restart
                # for one that already picked up this switch.
                _write_pending(state_dir, codex_home, None)
                return UNKNOWN
        started = time.time()
        outcome = _check_and_restart(codex_home)
        if state_dir is not None:
            _record_pending(state_dir, codex_home, outcome, started=started)
        return outcome
    except Exception:  # the switch is written; report, don't fail it
        logger.debug("Codex background-server reload failed", exc_info=True)
        return UNKNOWN
    finally:
        if lock is not None:
            lock.release()


def retry_pending(codex_home: Path, state_dir: Path, *, wait_s: float = 0) -> str | None:
    """Finish a reload an earlier switch skipped, once no session is running.

    Returns the outcome when a restart was attempted, else ``None`` (nothing
    pending, still waiting, or another process is already on it). ``wait_s``
    is how long to let that other process finish. Cheap when nothing is
    pending: one file read. Never raises.
    """
    lock = None
    try:
        if read_pending(state_dir, codex_home) is None:
            return None
        lock = _reload_lock(state_dir)
        if not lock.acquire(timeout=wait_s):
            lock = None
            return None  # a switch or another retry is on it
        # Re-read under the lock: a switch may have replaced or cleared it.
        started = time.time()
        record = read_pending(state_dir, codex_home)
        if record is None:
            return None
        codex_home = Path(_home_key(codex_home))
        if not os.path.lexists(_control_socket(codex_home)):
            _record_pending(state_dir, codex_home, NOT_RUNNING, record, started)
            return None  # the server is gone; the next one reads auth.json
        recorded = record.get("daemonPid")
        if recorded is not None and daemon_pid(codex_home) not in (None, recorded):
            # Restarted since (by hand or by Codex), so it has the new login.
            _record_pending(state_dir, codex_home, RESTARTED, record, started)
            return None
        if sessions_running() is not False:
            return None  # still busy, or can't tell: try again later
        outcome = _check_and_restart(codex_home)
        _record_pending(state_dir, codex_home, outcome, record, started)
        return outcome if outcome in (RESTARTED, FAILED) else None
    except Exception:
        logger.debug("Codex background-server retry failed", exc_info=True)
        return None
    finally:
        if lock is not None:
            lock.release()


def watch_pending(
    codex_home: Path, state_dir: Path, *,
    wait: Callable[[float], object], retry: Callable[[], object],
) -> None:
    """Call ``retry`` as soon as the sessions blocking a skipped reload exit,
    until nothing is pending: people quit Codex and resume it within seconds.

    ``wait(seconds)`` sleeps, and returns true to stop watching.
    """
    retries = EXIT_RETRIES
    while read_pending(state_dir, codex_home) is not None:
        sessions = session_pids()
        if sessions:
            retries = EXIT_RETRIES
            relist = time.monotonic() + SESSION_RELIST_S
            while sessions and time.monotonic() < relist:
                if wait(SESSION_EXIT_POLL_S) or read_pending(state_dir, codex_home) is None:
                    return
                sessions = [pid for pid in sessions if process_alive(pid)]
            if sessions:
                continue
        elif sessions is not None and retries:
            retries -= 1
            if wait(EXIT_RETRY_S):
                return
        elif wait(BLOCKED_RETRY_S):
            return
        retry()


def blocking_sessions(codex_home: Path, state_dir: Path) -> list[int]:
    """The sessions a skipped reload is waiting for; empty when none is
    waiting or they can't be listed."""
    if read_pending(state_dir, codex_home) is None:
        return []
    return session_pids() or []


def retry_after_exit(codex_home: Path, state_dir: Path) -> str | None:
    """:func:`retry_pending` for sessions that exited just now, allowing the
    server a few seconds to drop their connections."""
    outcome = retry_pending(codex_home, state_dir)
    for _ in range(EXIT_RETRIES):
        if (outcome is not None or read_pending(state_dir, codex_home) is None
                or session_pids() != []):
            break
        time.sleep(EXIT_RETRY_S)
        outcome = retry_pending(codex_home, state_dir)
    return outcome


def spawn_watcher(codex_home: Path, state_dir: Path) -> None:
    """Finish a skipped reload from a detached process, so it needs no ccswap
    window, menu bar or auto-switch open. Does nothing when none is waiting.
    Never raises: the switch it follows is already written."""
    if sys.platform == "win32":
        return  # session_pids can't tell sessions apart there, so no restart
    try:
        if read_pending(state_dir, codex_home) is None:
            return
        subprocess.Popen(
            # -P: never import from the user's cwd (a stray json.py would run)
            [sys.executable, "-P", "-c",
             "from ccswap.codex_daemon import _watcher_main; _watcher_main()",
             _home_key(codex_home), str(Path(state_dir).resolve())],
            cwd=state_dir,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,  # outlives this command and its terminal
        )
    except Exception:
        logger.debug("Codex session watcher not started", exc_info=True)


def _watcher_main() -> None:
    """Entry point of the detached process."""
    finish_pending(Path(sys.argv[1]), Path(sys.argv[2]))


def finish_pending(codex_home: Path, state_dir: Path) -> None:
    """Wait for the blocking sessions to exit and finish the reload. One
    process does this at a time; it also picks up reloads queued meanwhile.
    Ends when nothing is pending, at the latest when the marker expires."""
    from ccswap.locking import FileLock

    # Its own lock: holding the reload lock while waiting would block switches.
    lock = FileLock(Path(state_dir) / _WATCH_LOCK_FILENAME)
    if not lock.acquire(timeout=_WATCH_LOCK_WAIT_S):
        return
    try:
        watch_pending(codex_home, state_dir, wait=time.sleep,
                      retry=lambda: retry_pending(codex_home, state_dir))
    finally:
        lock.release()
