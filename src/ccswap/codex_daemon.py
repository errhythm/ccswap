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
directly). Whatever cannot be told counts as "a session is running": the
restart is skipped and the hint says how to do it by hand.

``codex app-server daemon restart`` detaches the new server itself (its own
session, stdin/stdout on /dev/null, stderr to its log, reparented to init;
checked against Codex 0.179), so the call returns in about a second and the
server outlives ccswap. It does start it with the caller's environment, which every Codex session then runs its
tools under. So the restart reuses the running server's own environment rather
than ccswap's (a menu bar or launchd agent has a bare PATH; a dev shell may
carry a virtualenv). If that environment cannot be read, the restart is skipped.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

from ccswap import spawn

logger = logging.getLogger(__name__)

RESTART_COMMAND = "codex app-server daemon restart"

# Outcomes recorded on a switch result as ``"daemon"``.
RESTARTED = "restarted"        # server restarted; new sessions use the new login
SKIPPED_SESSIONS = "skipped-sessions"  # a session is running; server left alone
NOT_RUNNING = "not-running"    # no shared server; the next launch reads auth.json
UNKNOWN = "unknown"            # couldn't tell; server left alone
NO_CLI = "no-cli"              # a server may be running, but no codex command to restart it
FAILED = "failed"              # restart attempted and did not succeed
PENDING = "pending"            # the caller reloads it later (the menu bar, off its main thread)

_VERSION_TIMEOUT_S = 15
_RESTART_TIMEOUT_S = 60
_SCAN_TIMEOUT_S = 5


def _control_socket(codex_home: Path) -> Path:
    return codex_home / "app-server-control" / "app-server-control.sock"


def _codex_binary(codex_home: Path) -> str | None:
    """The Codex CLI; launchd's PATH lacks ``~/.local/bin``, so fall back to
    the copy Codex installs for its managed server."""
    found = shutil.which("codex")
    if found:
        return found
    managed = codex_home / "packages" / "app-server-daemon" / "current" / "bin" / "codex"
    return str(managed) if managed.is_file() and os.access(managed, os.X_OK) else None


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


def daemon_running(binary: str) -> bool | None:
    """Whether this Codex home's shared server is running; ``None`` if unknown.

    ``False`` only for the two answers that mean "no server": a CLI without the
    ``daemon`` subcommand, and a control socket nothing is listening on.
    """
    try:
        completed = spawn.run(
            [binary, "app-server", "daemon", "version"],
            capture_output=True, text=True, timeout=_VERSION_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError) as exc:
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
        return False  # this CLI predates the shared server
    if completed.returncode != 0 and "failed to connect" in stderr and (
        "No such file or directory" in stderr or "Connection refused" in stderr
    ):
        return False  # no socket, or a stale one with no listener
    return None


def _is_daemon_process(command: str) -> bool:
    """The shared server's own processes, which are not sessions."""
    tokens = command.split()
    if "--managed-daemon" in tokens:
        return True
    return any(
        tokens[i:i + 2] == ["app-server", "daemon"] for i in range(len(tokens) - 1)
    )


def sessions_running() -> bool | None:
    """Whether any Codex process other than the shared server is alive.

    Anything named ``codex`` counts (the TUI, ``codex exec``, a ``proxy``
    client, ChatGPT.app's bundled ``codex``, ``--no-daemon`` sessions) except
    the server's own processes. ``None`` when the process table can't be read.
    """
    if sys.platform == "win32":
        return None  # tasklist has no command lines to tell the server apart
    try:
        found = subprocess.run(
            ["pgrep", "-x", "codex"], capture_output=True, text=True,
            timeout=_SCAN_TIMEOUT_S,
        )
        if found.returncode == 1:
            return False
        if found.returncode != 0:
            return None
        pids = [pid for pid in found.stdout.split() if pid.isdigit()]
        if not pids:
            return False
        listed = subprocess.run(
            ["ps", "-o", "pid=,args=", "-p", ",".join(pids)],
            capture_output=True, text=True, timeout=_SCAN_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("Codex session scan failed: %s", exc)
        return None
    for line in (listed.stdout or "").splitlines():
        pid, _, command = line.strip().partition(" ")
        if pid.isdigit() and not _is_daemon_process(command):
            return True
    return False


def daemon_pid(codex_home: Path) -> int | None:
    """The running server's pid from Codex's pid file, checked against ``ps``."""
    try:
        record = json.loads(
            (codex_home / "app-server-daemon" / "daemon.pid").read_text(encoding="utf-8")
        )
        pid = record.get("pid") if isinstance(record, dict) else None
        if type(pid) is not int or pid <= 0:
            return None
        listed = subprocess.run(
            ["ps", "-o", "args=", "-p", str(pid)], capture_output=True, text=True,
            timeout=_SCAN_TIMEOUT_S,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return pid if "--managed-daemon" in (listed.stdout or "").split() else None


def clients_connected(codex_home: Path, pid: int) -> bool | None:
    """Whether anything is attached to the server's control socket.

    Each accepted connection shows up in ``lsof`` under the socket's path, so
    more than the listener means a client. ``None`` when that can't be read.
    """
    try:
        target = os.path.realpath(_control_socket(codex_home))
        listed = subprocess.run(
            ["lsof", "-a", "-U", "-p", str(pid), "-F", "n"],
            capture_output=True, text=True, timeout=_SCAN_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        # Includes a missing lsof: without it a client not named codex (an
        # editor integration, a wrapper) would go unseen, so it is unknown.
        logger.debug("Codex client scan failed: %s", exc)
        return None
    if listed.returncode != 0:
        return None
    names = [line[1:] for line in (listed.stdout or "").splitlines() if line.startswith("n")]
    on_socket = sum(1 for name in names if os.path.realpath(name) == target)
    if on_socket == 0:
        return None  # not even the listener: this isn't the server we think
    return on_socket > 1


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


def _codex_helper_dir(entry: str, home: Path) -> bool:
    """A PATH entry Codex prepends itself on every start.

    ``<home>/tmp/arg0-*/<dir>`` (its arg0 dispatch links, per process) and
    ``<home>/packages/<pkg>/releases/<version>/codex-path`` (bundled tools such
    as rg). Anything else under CODEX_HOME, e.g. ``~/.codex/bin``, is the user's.
    """
    try:
        parts = Path(entry).resolve().relative_to(home).parts
    except (OSError, ValueError):
        return False
    if len(parts) >= 2 and parts[0] == "tmp" and parts[1].startswith("arg0-"):
        return True
    return (len(parts) == 5 and parts[0] == "packages" and parts[2] == "releases"
            and parts[4] == "codex-path")


def _restart_environment(codex_home: Path, pid: int) -> dict[str, str] | None:
    """The running server's environment, minus what Codex itself prepends."""
    env = _process_environment(pid)
    if env is None:
        return None
    home = Path(codex_home).resolve()
    # Drop Codex's own helper dirs so restarts don't pile up stale entries.
    env["PATH"] = os.pathsep.join(
        entry for entry in env["PATH"].split(os.pathsep)
        if entry and not _codex_helper_dir(entry, home)
    )
    if "CODEX_HOME" in os.environ:
        env["CODEX_HOME"] = os.environ["CODEX_HOME"]  # address the same server
    return env


def restart_daemon(binary: str, env: dict[str, str]) -> bool:
    try:
        completed = spawn.run(
            [binary, "app-server", "daemon", "restart"],
            capture_output=True, text=True, timeout=_RESTART_TIMEOUT_S, env=env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("codex daemon restart failed: %s", exc)
        return False
    payload = _last_json(completed.stdout or "")
    return completed.returncode == 0 and (payload or {}).get("status") == "restarted"


def reload_after_switch(codex_home: Path) -> str:
    """Restart the shared server so it loads the new login, unless that would
    interrupt a running session. Returns one of the outcome constants."""
    binary = _codex_binary(codex_home)
    if binary is None:
        # No CLI to ask; a control socket means a server may still be there.
        return NO_CLI if os.path.lexists(_control_socket(codex_home)) else NOT_RUNNING
    running = daemon_running(binary)
    if running is False:
        return NOT_RUNNING
    if running is None:
        return UNKNOWN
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
