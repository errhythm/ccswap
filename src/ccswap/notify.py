"""Run a user command when an auto-switch engine reports something worth knowing.

``notify.command`` in settings.json names a shell command. For each event
whose kind is listed in ``notify.events``, the engine hands it to
:class:`EventNotifier`, which runs the command with:

- the event's ``--json`` payload (``AutoSwitchEvent.to_json`` plus
  ``provider``) on stdin;
- ``CCSWAP_EVENT`` (the kind), ``CCSWAP_PROVIDER`` (``claude``, ``codex`` or
  ``agy``), ``CCSWAP_TITLE`` (a short heading) and ``CCSWAP_MESSAGE`` (the
  line ``ccswap auto`` prints) in the environment.

The command is the transport (a push service, a chat webhook, Messages on
macOS, a desktop notifier), so ccswap ships none and adds no dependency.

The Claude, Codex and Antigravity engines all call the notifier, so every
frontend that hosts one gets it. A dry-run engine never notifies.

The command runs on its own thread, so a slow command never delays a tick,
and after ``COMMAND_TIMEOUT_S`` it is killed with everything it started. The thread is not a daemon:
``ccswap auto --once`` exits right after its tick, and the notification it
just triggered must still go out, so exit waits at most the timeout.

Failures are logged, never raised: a broken notifier must not stop
switching. The kinds that recur while a condition lasts (``all-exhausted``
on every blocked tick, ``account-exhausted``, a repeated ``error``, ``switch-blocked``,
``agy-recovery-required``, ``relogin-required``, ``codex-credits-spent``,
``codex-restart-needed``) are sent once per distinct message per
``REPEAT_S``, with digits ignored so a moving reset time or count still
counts as the same message. An event whose ``dedup_key`` is set is keyed on
that instead, so ``switch-blocked`` repeats once per active account,
``account-exhausted`` once per exhausted slot,
``agy-recovery-required`` once per Antigravity account,
``relogin-required`` once per Claude account and
``codex-credits-spent`` and ``codex-restart-needed`` once per Codex account. The engine already
reports every other kind once per change, account or reset, so those are
always sent.

Adapted from realiti4/claude-swap PR #577 (MIT).
"""

from __future__ import annotations

import json
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

from ccswap.settings import NotifySettings, load_notify_settings

_logger = logging.getLogger("ccswap")

COMMAND_TIMEOUT_S = 30.0
REPEAT_S = 3600.0

# Kinds the engine emits on every tick while the condition lasts.
_REPEATING = frozenset({
    "all-exhausted", "account-exhausted", "error", "switch-blocked",
    "agy-recovery-required", "relogin-required", "codex-credits-spent",
    "codex-restart-needed",
})

_TITLES = {
    "switch": "Auto-switched account",
    "account-quarantined": "Account quarantined",
    "account-unquarantined": "Account back in rotation",
    "account-exhausted": "Account exhausted",
    "all-exhausted": "All accounts exhausted",
    "error": "Auto-switch error",
    "switch-blocked": "Auto-switch blocked",
    "agy-recovery-required": "Login needs recovery",
    "relogin-required": "Login expired",
    "config-warning": "Configuration warning",
    "waste-warning": "Quota about to go unused",
    "spend-active": "Extra usage spend started",
    "spend-increase": "Extra usage spend increased",
    "codex-credits-spent": "Credits spent",
    "codex-restart-needed": "Restart needed to change account",
    "codex-credit-override": "Credit guard overridden",
    "burn-switch": "Switched default model",
    "daemon-reload": "Codex background server",
}

_PROVIDER_NAMES = {
    "claude": "Claude Code",
    "codex": "Codex",
    "agy": "Antigravity",
    "opencode-ultra": "OpenCode",
    "burn": "Burn Router",
}


def parse_event_kinds(value: str | None) -> frozenset[str]:
    """Split ``notify.events`` into a set of kinds (trimmed, lowercased)."""
    if not value:
        return frozenset()
    return frozenset(p.strip().lower() for p in value.split(",") if p.strip())


def event_title(kind: str, provider: str) -> str:
    name = _PROVIDER_NAMES.get(provider, provider)
    return f"{name}: {_TITLES.get(kind, kind)}"


def _run_shell(command: str, payload: str, env: dict[str, str]) -> int:
    """Run ``command`` through the platform shell; return its exit code."""
    windows = sys.platform == "win32"
    with subprocess.Popen(
        command if windows else ["/bin/sh", "-c", command],
        shell=windows,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        # On Windows a grandchild holding stderr would block the pipe drain.
        stderr=subprocess.DEVNULL if windows else subprocess.PIPE,
        text=True,
        env=env,
        start_new_session=not windows,  # its own process group, killed as one
    ) as proc:
        try:
            _, stderr = proc.communicate(payload, timeout=COMMAND_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            _kill_tree(proc)
            raise
    if proc.returncode != 0:
        err = (stderr or "").strip().splitlines()
        _logger.warning(
            "notify.command exited %d%s",
            proc.returncode,
            f": {err[-1][:200]}" if err else "",
        )
    return proc.returncode


def _kill_tree(proc: subprocess.Popen) -> None:
    """Kill the shell and every process it started, not just the shell."""
    try:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    proc.kill()


class EventNotifier:
    """Select, de-duplicate and dispatch auto-switch events to ``notify.command``."""

    def __init__(
        self,
        settings: NotifySettings,
        provider: str,
        *,
        clock: Callable[[], float] = time.monotonic,
        runner: Callable[[str, str, dict[str, str]], int] = _run_shell,
        background: bool = True,
    ):
        self.command = settings.command
        self.kinds = parse_event_kinds(settings.events)
        self.provider = provider
        self._clock = clock
        self._runner = runner
        self._background = background
        self._sent: dict[tuple[str, str, str], float] = {}
        self._lock = threading.Lock()

    @classmethod
    def for_engine(cls, backup_dir: Path, provider: str, dry_run: bool) -> EventNotifier | None:
        """The notifier settings.json asks for; None for a dry run or no command."""
        if dry_run:
            return None
        try:
            settings = load_notify_settings(backup_dir)
        except Exception as e:  # settings trouble must not stop the engine
            _logger.warning("notify: could not read settings: %s", e)
            return None
        return cls(settings, provider) if settings.command else None

    def wants(self, event) -> bool:
        kind = event.kind
        if not self.command or kind not in self.kinds:
            return False
        return not getattr(event, "dry_run", False)

    def _first_in_window(self, event, message: str) -> bool:
        kind = event.kind
        if kind not in _REPEATING:
            return True
        dedup_key = getattr(event, "dedup_key", None)
        if dedup_key is not None:
            key = (kind, "key", dedup_key)
        else:
            key = (kind, "message", re.sub(r"\d+", "#", message))
        now = self._clock()
        with self._lock:
            for k in [k for k, t in self._sent.items() if now - t >= REPEAT_S]:
                del self._sent[k]
            if key in self._sent:
                return False
            self._sent[key] = now
            return True

    def handle(self, event) -> None:
        """Send ``event`` if selected and not a recent repeat. Never raises."""
        try:
            if not self.wants(event):
                return
            kind = event.kind
            message = event.human()
            if not self._first_in_window(event, message):
                return
            payload = json.dumps({**event.to_json(), "provider": self.provider})
            env = {
                **os.environ,
                "CCSWAP_EVENT": kind,
                "CCSWAP_PROVIDER": self.provider,
                "CCSWAP_TITLE": event_title(kind, self.provider),
                "CCSWAP_MESSAGE": message,
            }
            if self._background:
                threading.Thread(
                    target=self._dispatch,
                    args=(payload, env),
                    name="ccswap-notify",
                    daemon=False,
                ).start()
            else:
                self._dispatch(payload, env)
        except Exception as e:  # never let notification break switching
            _logger.warning("notify: could not send %s event: %s", event.kind, e)

    def _dispatch(self, payload: str, env: dict[str, str]) -> None:
        try:
            self._runner(self.command, payload, env)
        except subprocess.TimeoutExpired:
            _logger.warning(
                "notify.command timed out after %.0fs and was killed", COMMAND_TIMEOUT_S
            )
        except Exception as e:
            _logger.warning("notify.command failed: %s", e)
