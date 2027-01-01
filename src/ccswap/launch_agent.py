"""Run ``cswap menubar`` or ``cswap auto`` as a launchd LaunchAgent.

Both block the terminal that started them, so they die with that terminal — and
never come back after a logout or reboot. launchd is the native macOS answer: a
per-user LaunchAgent starts the command at login and restarts it if it crashes.
(The wrapper ``.app`` the menu bar runs inside is
``ccswap.app_bundle``'s business: ``cswap menubar`` builds it and execs
into it itself, so launchd only ever needs the console script.)

Two decisions here are worth stating, because both differ from the obvious
approach:

*The plist pins the console script, not ``sys.executable``.* A LaunchAgent
outlives upgrades, and the two paths age differently: ``uv tool upgrade`` (and
``cswap upgrade``) rebuilds the tool's virtualenv — ``sys.executable`` points
inside that virtualenv and can be replaced — while the console script keeps its
path across upgrades. Pinning the script means an upgraded cswap needs a
``launchctl kickstart``, not a reinstalled service. ``sys.executable -m
ccswap`` stays as the fallback for installs that expose no console script.

*Logs go to ``~/Library/Logs``, not ``/tmp``.* ``/tmp`` is world-writable and
periodically purged, so a crash log can vanish before anyone reads it, and a
predictable world-writable path is a poor place to point a long-lived writer.

Everything here is macOS-only; callers guard on ``sys.platform`` and the public
functions refuse rather than half-work elsewhere.
"""

from __future__ import annotations

import os
import plistlib
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path

from ccswap.exceptions import ClaudeSwitchError
from ccswap.fsutil import atomic_write_bytes

LABEL = "com.ccswap.menubar"
AUTO_LABEL = "com.ccswap.auto"
HUB_LABEL = "com.ccswap.hub"
GUARD_LABEL = "com.ccswap.guard"
KEEPER_LABEL = "com.ccswap.keeper"

# Label -> (subcommand args, launchd ProcessType). A menu bar owner is a UI process;
# Background would have launchd apply throttled I/O and CPU bands to it. The
# auto-switch loop sleeps between polls and has nobody waiting on it, so
# Background is what it wants. The guard proxy sits in front of every Claude
# request, so it must not be throttled either.
_SERVICES = {
    LABEL: (("menubar",), "Interactive"),
    AUTO_LABEL: (("auto",), "Background"),
    HUB_LABEL: (("hub", "serve"), "Background"),
    GUARD_LABEL: (("guard", "serve"), "Standard"),
    KEEPER_LABEL: (("keeper", "run"), "Background"),
}

# launchd's default PATH is /usr/bin:/bin:/usr/sbin:/sbin, which covers
# `security` (Keychain reads) but not a Homebrew or ~/.local/bin `claude`. The
# menu bar shells out to detect running sessions, so seed a PATH that finds it.
_EXTRA_PATH_DIRS = ("~/.local/bin", "/opt/homebrew/bin", "/usr/local/bin")
_BASE_PATH_DIRS = ("/usr/bin", "/bin", "/usr/sbin", "/sbin")

# launchd does not inherit the installing shell's environment, so a user behind
# a proxy would get an agent that dials direct. Forward only these, never all.
# A key that is set but empty is forwarded too: urllib reads an empty lowercase
# name as cancelling its uppercase twin (`https_proxy=` switches off an
# `HTTPS_PROXY`), so dropping it would hand the agent a proxy the shell had
# turned off. launchd sets an empty string as an empty variable.
_FORWARDED_ENV_KEYS = (
    "https_proxy", "HTTPS_PROXY", "http_proxy", "HTTP_PROXY",
    "no_proxy", "NO_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR",
)

# `auto` must manage the same profile the installing shell does, or a custom
# config dir gets an agent that silently polls and switches ~/.claude instead.
_AUTO_FORWARDED_ENV_KEYS = ("CLAUDE_CONFIG_DIR", "CLAUDE_SECURESTORAGE_CONFIG_DIR")

# `launchctl bootout` can return before launchd has finished tearing the
# job down, and a `bootstrap` inside that window fails with "Operation
# already in progress". Poll until the job is really gone instead of
# assuming bootout was synchronous (Homebrew's services code does the same).
_UNLOAD_TIMEOUT_SECONDS = 5.0
_UNLOAD_POLL_SECONDS = 0.1
_AUTO_STOP_TIMEOUT_SECONDS = 60.0
# How long turning auto-switch on waits for its process to take the engine lock.
_AUTO_START_TIMEOUT_SECONDS = 10.0

# The menu bar writes its pid here, in the backup dir, once it handles
# SIGUSR1 as a restart request. Builds from before that never write it.
RESTART_MARKER = "menubar-restart.pid"


def _require_macos() -> None:
    if sys.platform != "darwin":
        raise ClaudeSwitchError(
            "The launchd service is only available on macOS."
        )


def plist_path(label: str = LABEL, home: Path | None = None) -> Path:
    """Absolute path of the LaunchAgent plist for ``label``."""
    return (home or Path.home()) / "Library" / "LaunchAgents" / f"{label}.plist"


def log_paths(label: str = LABEL, home: Path | None = None) -> tuple[Path, Path]:
    """``(stdout, stderr)`` log destinations for ``label``."""
    logs = (home or Path.home()) / "Library" / "Logs"
    return logs / f"{label}.log", logs / f"{label}.err"


def service_target(label: str = LABEL, uid: int | None = None) -> str:
    """launchd service target, e.g. ``gui/501/com.ccswap.menubar``."""
    return f"gui/{os.getuid() if uid is None else uid}/{label}"


def domain_target(uid: int | None = None) -> str:
    """launchd domain target, e.g. ``gui/501``."""
    return f"gui/{os.getuid() if uid is None else uid}"


def resolve_program() -> list[str]:
    """Argv prefix that launchd should run, minus the subcommand.

    Prefers the installed console script (stable across upgrades, see the
    module docstring) and falls back to running the package through the
    interpreter that is executing right now.

    The path is made absolute but deliberately NOT resolved: a `uv tool
    install` puts a symlink at ``~/.local/bin/cswap`` pointing into the tool's
    virtualenv, and resolving it would write that virtualenv-internal path
    into the plist — the very path this module avoids pinning, since a
    reinstall recreates the virtualenv while the symlink keeps its name.
    """
    candidate = sys.argv[0] if sys.argv and sys.argv[0] else None
    if candidate is not None:
        absolute = Path(os.path.abspath(candidate))
        if absolute.name == "ccswap" and absolute.is_file():
            return [str(absolute)]

    which = shutil.which("ccswap")
    if which:
        return [str(Path(os.path.abspath(which)))]

    # From the menu bar, sys.executable is the copy inside the wrapper .app.
    from ccswap.update_check import install_python

    return [install_python(), "-P", "-m", "ccswap"]


def _path_env(program: list[str]) -> str:
    """PATH for the agent, with the program's own directory first."""
    dirs: list[str] = []
    first = Path(program[0]).parent
    if str(first) not in ("", "."):
        dirs.append(str(first))
    for extra in (*_EXTRA_PATH_DIRS, *_BASE_PATH_DIRS):
        expanded = os.path.expanduser(extra)
        if expanded not in dirs:
            dirs.append(expanded)
    return ":".join(dirs)


def _forwarded_env(label: str, env: Mapping[str, str]) -> dict[str, str]:
    """Allowlisted variables of ``env`` for the agent."""
    forwarded = {k: env[k] for k in _FORWARDED_ENV_KEYS if k in env}
    if label in (AUTO_LABEL, HUB_LABEL, GUARD_LABEL, KEEPER_LABEL):
        # All of them use the installing shell's Claude profile; the hub and the
        # keeper use its Codex home too, and the keeper its Grok home.
        keys = _AUTO_FORWARDED_ENV_KEYS + (("CODEX_HOME",) if label in (HUB_LABEL, KEEPER_LABEL) else ())
        keys += ("GROK_HOME",) if label == KEEPER_LABEL else ()
        # Inside `ccswap run` the config dir is a throwaway profile under
        # <backup>/sessions/ (Codex: <backup>/codex/sessions/), which a login
        # service must not pin itself to.
        forwarded.update(
            {
                k: env[k]
                for k in keys
                if k in env and Path(env[k]).parent.name != "sessions"
            }
        )
    return forwarded


def build_plist(
    program: list[str] | None = None,
    label: str = LABEL,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    extra_args: tuple[str, ...] = (),
) -> bytes:
    """Serialize the LaunchAgent plist.

    Built with :mod:`plistlib` rather than a formatted XML string so paths
    containing ``&`` or ``<`` cannot produce a plist launchd refuses to parse.
    """
    program = program or resolve_program()
    subcommand, process_type = _SERVICES[label]
    out_log, err_log = log_paths(label, home)
    env = os.environ if env is None else env
    forwarded = _forwarded_env(label, env)
    return plistlib.dumps(
        {
            "Label": label,
            **({"AssociatedBundleIdentifiers": [LABEL]} if label == LABEL else {}),
            "ProgramArguments": [*program, *subcommand, *extra_args],
            "RunAtLoad": True,
            # Restart a crash, but respect a deliberate Quit. The menu bar's
            # quit handler calls rumps.quit_application(), a clean exit(0);
            # under a bare `KeepAlive: True` launchd would relaunch it at once
            # and the Quit item would do nothing the user can see. `auto` also
            # exits 0 on SIGTERM.
            "KeepAlive": {"SuccessfulExit": False},
            "ProcessType": process_type,
            "EnvironmentVariables": {"PATH": _path_env(program), **forwarded},
            "StandardOutPath": str(out_log),
            "StandardErrorPath": str(err_log),
        }
    )


def _launchctl(*args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["launchctl", *args],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as e:  # pragma: no cover - launchctl is in the base OS
        raise ClaudeSwitchError("launchctl not found; is this macOS?") from e


def _wait_until_unloaded(
    label: str = LABEL,
    uid: int | None = None,
    timeout: float = _UNLOAD_TIMEOUT_SECONDS,
) -> bool:
    """Block until launchd has dropped the job. True if it went away in time."""
    deadline = time.monotonic() + timeout
    while is_loaded(label, uid):
        if time.monotonic() >= deadline:
            return False
        time.sleep(_UNLOAD_POLL_SECONDS)
    return True


def is_loaded(label: str = LABEL, uid: int | None = None) -> bool:
    """Whether launchd currently knows about the service."""
    return _launchctl("print", service_target(label, uid)).returncode == 0


def restart_running(
    uid: int | None = None, backup_dir: Path | None = None, skip: tuple[str, ...] = ()
) -> dict[str, bool]:
    """Restart every running ccswap service on the installed build.

    Returns label -> restarted for each service that had a process; False
    means it still runs the old build. The plist pins the console script,
    which keeps its path across upgrades, so an upgrade only needs the running
    process replaced, not a reinstall. A loaded service with no process (a
    menu bar the user quit) stays stopped.
    """
    _require_macos()
    restarted = {}
    for label in _SERVICES:
        if label in skip:
            continue
        pid = status(label, uid)["pid"]
        if pid is None:
            continue
        if label == LABEL:
            restarted[label] = _ask_menubar_restart(pid, backup_dir)
        elif label == AUTO_LABEL:
            restarted[label] = _restart_auto(pid, uid)
        else:
            restarted[label] = _launchctl("kickstart", "-k", service_target(label, uid)).returncode == 0
    return restarted


def _ask_menubar_restart(pid: int, backup_dir: Path | None) -> bool:
    # kickstart -k could kill the menu bar mid-switch. SIGUSR1 has it wait for
    # credential writes and re-exec, as after an in-menu update. SIGUSR1 kills
    # a build without the handler, so only the pid in the marker gets one.
    if backup_dir is None:
        from ccswap.paths import get_backup_root

        backup_dir = get_backup_root()
    try:
        if int((backup_dir / RESTART_MARKER).read_text()) != pid:
            return False
        os.kill(pid, signal.SIGUSR1)
    except (OSError, ValueError):
        return False
    return True


def _stop_auto(pid: int, uid: int | None) -> bool:
    # launchd (kickstart -k, bootout) sends SIGTERM, then SIGKILL once its exit
    # timeout (5s) runs out, which can cut a switch short. On SIGTERM `auto`
    # exits after its current tick, so ask first and wait for it.
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass  # it already exited
    except OSError:
        return False
    deadline = time.monotonic() + _AUTO_STOP_TIMEOUT_SECONDS
    while status(AUTO_LABEL, uid)["pid"] == pid:
        if time.monotonic() >= deadline:
            return False
        time.sleep(_UNLOAD_POLL_SECONDS)
    return True


def _restart_auto(pid: int, uid: int | None) -> bool:
    if not _stop_auto(pid, uid):
        return False
    return _launchctl("kickstart", service_target(AUTO_LABEL, uid)).returncode == 0


def status(label: str = LABEL, uid: int | None = None, home: Path | None = None) -> dict:
    """Installed / loaded / running state, plus the pid when there is one."""
    _require_macos()
    printed = _launchctl("print", service_target(label, uid))
    loaded = printed.returncode == 0
    state: str | None = None
    pid: int | None = None
    if loaded:
        for line in printed.stdout.splitlines():
            # `launchctl print` nests sub-dictionaries — pid-local endpoints,
            # inherited environment — and those repeat keys the job itself
            # uses, `state` among them. The job's own fields are the ones at a
            # single tab, so anything deeper is a different object's field.
            if not line.startswith("\t") or line.startswith("\t\t"):
                continue
            stripped = line.strip()
            if state is None and stripped.startswith("state = "):
                state = stripped.removeprefix("state = ").strip()
            elif pid is None and stripped.startswith("pid = "):
                raw = stripped.removeprefix("pid = ").strip()
                if raw.isdigit():
                    pid = int(raw)
    return {
        "label": label,
        "installed": plist_path(label, home).exists(),
        "loaded": loaded,
        "state": state,
        "pid": pid,
        "plist": str(plist_path(label, home)),
    }


def _write_plist(label: str, home: Path | None, program: list[str],
                 extra_args: tuple[str, ...] = ()) -> Path:
    target = plist_path(label, home)
    target.parent.mkdir(parents=True, exist_ok=True)
    stdout, _ = log_paths(label, home)
    stdout.parent.mkdir(parents=True, exist_ok=True)
    # A forwarded proxy URL may contain credentials. Publish atomically, owner-only.
    atomic_write_bytes(target, build_plist(program, label, home, extra_args=extra_args))
    return target


def menubar_login_status(home: Path | None = None) -> str:
    """Whether the menu bar is configured for the next login, even if it was quit."""
    path = plist_path(LABEL, home)
    if sys.platform != "darwin" or not path.is_file():
        return "off"
    try:
        from Foundation import NSURL
        from ServiceManagement import SMAppService, SMAppServiceStatusRequiresApproval
    except ImportError:  # macOS before Ventura, or a CLI-only install
        return "on"
    url = NSURL.fileURLWithPath_(str(path))
    if SMAppService.statusForLegacyURL_(url) == SMAppServiceStatusRequiresApproval:
        return "requiresApproval"
    return "on"


def set_menubar_login(enabled: bool, home: Path | None = None) -> None:
    """Change the next login without starting a second menu bar or stopping this one."""
    _require_macos()
    target = plist_path(LABEL, home)
    if not enabled:
        target.unlink(missing_ok=True)
    elif not target.is_file():
        _write_plist(LABEL, home, resolve_program())


def install(
    label: str = LABEL,
    home: Path | None = None,
    program: list[str] | None = None,
    uid: int | None = None,
    extra_args: tuple[str, ...] = (),
) -> dict:
    """Write the plist and hand the service to launchd.

    Idempotent: an already-loaded service is booted out first, so running this
    after an upgrade re-reads the plist instead of failing with launchd's
    "service already loaded" (EEXIST, code 5).
    """
    _require_macos()
    program = program or resolve_program()
    target_plist = _write_plist(label, home, program, extra_args)
    out_log, err_log = log_paths(label, home)

    settled = True
    if is_loaded(label, uid):
        _launchctl("bootout", service_target(label, uid))
        settled = _wait_until_unloaded(label, uid)

    booted = _launchctl("bootstrap", domain_target(uid), str(target_plist))
    if booted.returncode != 0:
        detail = (booted.stderr or booted.stdout or "").strip()
        if not settled:
            detail = f"{detail}; the previous instance was still shutting down".lstrip("; ")
        raise ClaudeSwitchError(
            f"launchctl bootstrap failed (exit {booted.returncode})"
            + (f": {detail}" if detail else "")
        )

    return {
        "label": label,
        "plist": str(target_plist),
        "program": [*program, *_SERVICES[label][0], *extra_args],
        "stdout_log": str(out_log),
        "stderr_log": str(err_log),
    }


def uninstall(
    label: str = LABEL,
    home: Path | None = None,
    uid: int | None = None,
) -> dict:
    """Stop the service and delete its plist.

    Tolerates every partial state — loaded without a plist, a plist that was
    never bootstrapped, neither — because the point of an uninstall is to
    arrive at "gone", not to insist on the path taken to get there.
    """
    _require_macos()
    target_plist = plist_path(label, home)
    was_loaded = is_loaded(label, uid)
    if was_loaded:
        booted_out = _launchctl("bootout", service_target(label, uid))
        if booted_out.returncode != 0 and is_loaded(label, uid):
            detail = (booted_out.stderr or booted_out.stdout or "").strip()
            raise ClaudeSwitchError(
                f"launchctl bootout failed (exit {booted_out.returncode})"
                + (f": {detail}" if detail else "")
            )

    existed = target_plist.exists()
    if existed:
        target_plist.unlink()

    return {"label": label, "was_loaded": was_loaded, "removed_plist": existed}


def auto_state() -> str:
    """The background auto-switch service as one word.

    ``on`` (running), ``off`` (not installed), ``stopped`` (installed, but it
    exited: ``auto`` ends cleanly when another engine holds the lock, and
    launchd leaves a clean exit alone) or ``unsupported`` (not macOS).
    """
    if sys.platform != "darwin":
        return "unsupported"
    service = status(AUTO_LABEL)
    if service["pid"] is not None:
        return "on"
    return "stopped" if service["installed"] else "off"


def set_auto(enabled: bool, backup_dir: Path) -> None:
    """Turn the background auto-switch service on or off, and see it through.

    Turning it on refuses while another engine runs (the service would start
    and exit), and returns only once the service runs an engine of its own.
    """
    _require_macos()
    if not enabled:
        if (pid := status(AUTO_LABEL)["pid"]) is not None:
            _stop_auto(pid, None)
        uninstall(AUTO_LABEL)
        _wait_until_unloaded(AUTO_LABEL)
        return

    from ccswap.autoswitch import engine_holder, hold_engine_lock

    if status(AUTO_LABEL)["pid"] is not None:
        return
    lock = hold_engine_lock(backup_dir, "claude", dry_run=False)  # LockError names the holder
    if lock is not None:
        lock.release()
    install(AUTO_LABEL)
    deadline = time.monotonic() + _AUTO_START_TIMEOUT_SECONDS
    while (pid := status(AUTO_LABEL)["pid"]) is None or pid != engine_holder(backup_dir, "claude"):
        if time.monotonic() >= deadline:
            if pid is not None:
                return  # up, only slow to start
            raise ClaudeSwitchError(
                f"The auto-switch service did not stay running. See {log_paths(AUTO_LABEL)[1]}"
            )
        time.sleep(_UNLOAD_POLL_SECONDS)
