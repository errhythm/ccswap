"""UI-agnostic menu bar state and actions, shared by the popover and classic shells.

Signatures and the payload shape below are frozen (menu bar phase).

Threading: shells own the timers. ``tick()`` and ``payload()`` run on the main
thread; refresh workers only rebind plain attributes and append to lock-guarded
queues, so nothing here touches AppKit. Actions run on the main thread, or (the
popover's slow ones) on one action thread at a time: ``notify``, ``alert`` and
the follow-up refresh from there queue for ``tick()`` via ``_on_main``.

Payload (``build_payload``), pushed to the popover page as JSON::

    {"schemaVersion": 1,
     "lastCheckedAt": float | None,          # epoch seconds
     "health": {"label": str, "attention": bool},
     "title": {"setting": str, "resolved": str, "text": str},
     "settings": {"style", "background", "titleProvider", "titlePct", "showAccountName",
                  "titleScoped", "refreshInterval", "launchAtLogin", "threshold", "strategy",
                  "claudeIntegrations": {"statusline": bool, "mod": bool}},
     "history": [str, ...],                  # Claude switch log lines
     "providers": [
        json_output.provider_entry(spec, section, error) + {
            "autoSwitch": {"enabled": bool, "running": bool, "failure": str | None} | None,
            "refreshing": bool,
            "addToken": bool,
            "addCommand": str | None}],  # set when adding needs a terminal sign-in
     "update": {"version": str, "busy": bool} | None}  # a newer ccswap to install

``section.accounts[]`` rows: number, email, alias, active, disabled,
**json_output.usage_row_fields(...) (so ``windows`` and ``windowsSource``),
plus ``note`` (menubar.menu_note of the sentinel), ``plan`` (short plan name or null), ``loginNote``
(oauth.format_login_expiry) and ``usePlan`` (``list --json``'s, plus ``why``; null without one). Built from the controller's snapshots, never
from ``list_payload()`` (which fetches).
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable

from ccswap import launch_agent, notify, oauth, subscription
from ccswap.exceptions import ClaudeSwitchError, CredentialReadError, LockError
from ccswap.json_output import provider_entry, usage_row_fields
from ccswap.menubar import (
    EMPTY_SNAPSHOT,
    REFRESH_CHOICES,  # noqa: F401 - re-exported for shells
    EngineStoppedEvent,
    MenuBarSettings,
    _take_worker_snapshot,
    _usage_log_key,
    active_usage_age,
    engine_exit_applies,
    format_title,
    format_usage_log,
    health_label,
    menu_note,
    parse_switch_history,
    resolve_title_provider,
    should_surface_engine_error,
)
from ccswap.pace import iso_utc
from ccswap.settings import BACKGROUND_CHOICES, TITLE_PCT_CHOICES, load_settings, load_ui_settings, parse_model_names, set_setting, settings_stamp
from ccswap.snapshot_source import SnapshotSource
from ccswap.switcher import SENTINEL_NOTES, USAGE_RELOGIN_REQUIRED

PAYLOAD_SCHEMA_VERSION = 1

Notify = Callable[[str, str, str], None]  # title, subtitle, message
Alert = Callable[[str, str], None]  # title, message

APP = "ccswap"
UPDATE_CHECK_S = 6 * 3600  # update_check caches PyPI for a day; this only rereads it
DAEMON_RETRY_S = 60  # how often to retry a Codex server reload a session blocked (no engine)
STYLE_LATER = ("A refresh or switch is still running, so the menu bar didn't restart. "
               "The new style applies the next time it starts.")
STYLE_CHOICES = ("popover", "classic")
RELAUNCH_ENV = "CCSWAP_MENUBAR_RELAUNCH"  # tells the new process to wait for the old one's lock
RELAUNCH_EXIT = 75  # non-zero, so launchd's KeepAlive {SuccessfulExit: false} starts the job again
REFRESH_MIN_S, REFRESH_MAX_S = 15, 3600  # same bounds as settings menubar.refreshInterval
# Settings flag that turns a provider's hosted engine on (names kept for back-compat).
AUTO_FIELDS = {"claude": "auto_switch_enabled", "codex": "codex_auto_switch_enabled"}
CLAUDE_INTEGRATIONS = {"statusline": "claude.statusline", "mod": "claude.mod"}
CLAUDE_RESTART_NOTE = "Switch takes effect within ~30s — restart Claude Code to apply immediately."


def _engine_class(provider_id: str):
    """The auto-switch engine class for a provider (lazy imports), or None."""
    if provider_id == "claude":
        from ccswap.autoswitch import AutoSwitchEngine

        return AutoSwitchEngine
    if provider_id == "codex":
        from ccswap.codex_autoswitch import CodexAutoSwitchEngine

        return CodexAutoSwitchEngine
    return None


def _restart_note(spec, daemon: str | None = None) -> str:
    """What to tell the user after a switch of this provider.

    ``daemon`` is what happened to Codex's background server on this switch.
    """
    if spec.id == "claude":
        return CLAUDE_RESTART_NOTE
    if spec.id == "codex":
        from ccswap.codex import _codex_restart_hint

        return _codex_restart_hint(daemon)
    return f"Restart existing {spec.label} sessions to use the selected account."


class _Capture:
    """Hands the raw snapshot back next to the adapted one _take_worker_snapshot returns."""

    def __init__(self, source) -> None:
        self.source, self.raw = source, None

    def take(self, **kwargs):
        self.raw = self.source.take(**kwargs)
        return self.raw


def _keep(into: dict, result) -> None:
    """Copy a switcher's result dict (Codex reports its daemon outcome there)."""
    if isinstance(result, dict):
        into.update(result)


def _spawn(fn, *args) -> threading.Thread:
    thread = threading.Thread(target=fn, args=args, daemon=True)
    thread.start()
    return thread


def relaunch(python: str, args: list[str]) -> None:
    """Replace this menu bar with a new process; never returns.

    Not ``os.execv``: once AppKit is up, MenuBarAgent (macOS 26+) keeps the
    old image's record for the pid and cancels every connection from the
    re-exec'd one, so the new menu bar runs with no status item.
    """
    from ccswap.launch_agent import LABEL

    logging.shutdown()
    sys.stdout.flush()
    sys.stderr.flush()
    if os.environ.get("XPC_SERVICE_NAME") == LABEL:
        os._exit(RELAUNCH_EXIT)  # launchd starts the job again, still tracking it
    subprocess.Popen(
        [python, "-P", "-m", "ccswap", *args],
        env={**os.environ, RELAUNCH_ENV: "1"},
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )
    os._exit(0)


@dataclass
class ProviderState:
    """Everything the shells know about one registered provider."""

    id: str
    switcher: object | None = None
    error: str | None = None  # the switcher could not be built, or the last refresh failed
    snapshot: object | None = None  # raw models.AccountsSnapshot
    adapted: dict | None = None  # menubar._adapt_snapshot(snapshot)
    refreshing: bool = False
    engine: object | None = None  # running auto-switch engine, if any
    engine_failure: str | None = None


def _config_watch(switcher):
    """Claude: ~/.claude.json mtime, then the active email (cheap local reads)."""
    path = switcher._get_claude_config_path()

    def changed(adapted: dict) -> bool:
        current = switcher._get_current_account()
        email = current[0] if current else None
        return bool(email) and email != adapted.get("active_email")

    return path, changed


def _auth_watch(switcher):
    """Codex: auth.json mtime, then the active account number (also fires on logout)."""

    def changed(adapted: dict) -> bool:
        try:
            current = switcher.current_account_number()
        except Exception:
            return False  # unreadable auth store; keep the last good snapshot
        active = next((a[0] for a in adapted["accounts"] if a[2]), None)
        return current != active

    return switcher.auth_file, changed


# Providers with a cheap local "active account changed" signal; others are polled.
WATCHERS = {"claude": _config_watch, "codex": _auth_watch}


class MenuBarController:
    """State per provider, polling, auto-switch engines, notifications, actions."""

    def __init__(
        self,
        claude_switcher,
        backup_root: Path,
        log_path: Path,
        *,
        notify: Notify,
        alert: Alert,
        providers: dict | None = None,  # default: ccswap.providers.PROVIDERS
        on_interval_changed: Callable[[int], None] | None = None,
    ) -> None:
        if providers is None:
            from ccswap.providers import PROVIDERS as providers
        self.providers = providers
        self.backup_root = backup_root
        self.log_path = log_path
        # AppKit is main-thread only: from an action thread these queue for tick()
        self.notify = lambda *a: self._on_main(notify, *a)
        self.alert = lambda *a: self._on_main(alert, *a)
        self.on_interval_changed = on_interval_changed
        self.last_note: str | None = None  # outcome of the last add_login, for the popover reply
        self.last_switch_note: str | None = None  # Codex's post-switch note, for the popover reply
        self.last_switch_changed = True  # False when the last rotate kept the same account
        self._logger = getattr(claude_switcher, "_logger", None) or logging.getLogger("ccswap")
        self.settings = MenuBarSettings.load(backup_root)
        self._quota_stamp = settings_stamp(backup_root)
        self.quota_display = load_ui_settings(backup_root).effective_quota_display
        self.states: dict[str, ProviderState] = {}
        self._sources: dict[str, SnapshotSource] = {}
        self._watch: dict[str, tuple] = {}  # pid -> (path, changed(adapted), last mtime)
        self._roster_watch: dict[str, tuple] = {}  # pid -> (roster file, mtime at last refresh)
        self._lock = threading.Lock()
        self._results: list = []  # worker -> main: (pid, snapshot | None, error | None)
        self._events: list = []  # engine threads -> main: (pid, event)
        self._calls: list = []  # action thread -> main: (fn, args), run by tick()
        self._errors_surfaced: dict[str, dict[str, float]] = {}
        self._last_usage_log: dict = {}  # (provider, account num) -> last-logged key
        self._checked_at: float | None = None
        self._last_health: tuple[str, bool] | None = None
        self._claude_state: dict[str, bool | None] = dict.fromkeys(CLAUDE_INTEGRATIONS.values())
        self._claude_busy = False
        self._claude_note: tuple[bool, str] | None = None
        self._claude_dirty = False
        self._spawn = _spawn  # tests swap in a synchronous runner
        self._workers: list[threading.Thread] = []  # refresh and integration threads
        self._engine_threads: dict[str, threading.Thread | None] = {}
        self.update: str | None = None  # a newer ccswap this install can take
        self.updating = False
        self._update_checked: float | None = None  # monotonic
        self._update_dirty = False
        self._daemon_retried: float | None = None  # monotonic
        self._daemon_blockers: list[int] = []  # Codex sessions a reload waits for
        self._daemon_retrying = False
        self._restart_asked = False  # set from a signal handler; see request_restart()
        for pid, spec in providers.items():
            self.states[pid] = self._build_state(pid, spec, claude_switcher)

    def _build_state(self, pid, spec, claude_switcher) -> ProviderState:
        state = ProviderState(pid)
        try:
            state.switcher = claude_switcher if pid == "claude" else spec.factory()
            self._sources[pid] = SnapshotSource(state.switcher)
            if pid in WATCHERS:
                path, changed = WATCHERS[pid](state.switcher)
                self._watch[pid] = (path, changed, self._mtime(path))
            roster = getattr(state.switcher, "sequence_file", None)
            if roster is not None:
                self._roster_watch[pid] = (roster, self._mtime(roster))
        except Exception as e:  # one provider failing must not take the others down
            self._logger.warning("%s unavailable: %s", spec.label, e)
            state.switcher, state.error = None, str(e)
            self._sources.pop(pid, None)
            self._watch.pop(pid, None)
            self._roster_watch.pop(pid, None)
        return state

    @staticmethod
    def _mtime(path) -> float:
        try:
            return Path(path).stat().st_mtime
        except OSError:
            return 0.0

    # ---- lifecycle ------------------------------------------------------------
    def start(self) -> None:
        """First refresh, then start the engines the settings enable."""
        self._start_claude_work()
        self.refresh()
        for pid in self.states:
            if self._auto_enabled(pid):
                self._start_engine(pid)

    def stop(self, wait: float = 0) -> bool:
        """Stop every engine (quit, or before a relaunch).

        ``wait`` seconds bounds how long to join the engine threads; a relaunch
        passes one so a switch in progress finishes before the process is replaced.
        """
        threads = [t for t in self._engine_threads.values() if t is not None]
        for pid in self.states:
            self._stop_engine(pid)
        deadline = time.monotonic() + wait
        for thread in threads:
            thread.join(max(0.0, deadline - time.monotonic()))
        return not any(t.is_alive() for t in threads)

    def _track(self, thread) -> None:
        if isinstance(thread, threading.Thread):
            self._workers = [t for t in self._workers if t.is_alive()] + [thread]

    def quiesce(self, wait: float = 60) -> bool:
        """Before a relaunch: True once no thread can still be writing
        credentials. Refresh and integration workers go first, for up to
        ``wait`` seconds (one may be between spending a refresh token and
        saving its replacement). If one is still running, False, with the
        engines untouched, so auto-switching carries on. Otherwise the engines
        are stopped and joined to the end: a stopped engine finishes its
        current tick, which network timeouts bound, so there is no point
        where they are stopped but the restart is refused."""
        deadline = time.monotonic() + wait
        for thread in self._workers:
            thread.join(max(0.0, deadline - time.monotonic()))
        if any(t.is_alive() for t in self._workers):
            return False
        threads = [t for t in self._engine_threads.values() if t is not None]
        self.stop()
        for thread in threads:
            thread.join()
        # The restart marker still names this pid until relaunch() exits;
        # ignored, a late SIGUSR1 can't kill it with the engines stopped.
        if hasattr(signal, "SIGUSR1"):  # not on Windows
            signal.signal(signal.SIGUSR1, signal.SIG_IGN)
        return True

    # ---- refresh plumbing -----------------------------------------------------
    def refresh(self, provider_id: str | None = None, full: bool = False) -> None:
        """Start a background refresh for one provider (None = all), one worker each."""
        for pid in [provider_id] if provider_id else list(self.states):
            state = self.states.get(pid)
            if state is None or state.switcher is None or state.refreshing:
                continue  # in-flight guard: a provider's pacing state has one writer
            state.refreshing = True
            if pid in self._roster_watch:  # this refresh reads the roster as it is now
                path, _ = self._roster_watch[pid]
                self._roster_watch[pid] = (path, self._mtime(path))
            self._track(self._spawn(self._worker, pid, full))

    def _worker(self, pid: str, full: bool) -> None:
        # Worker thread: rebinds plain attributes and queues the result; the main
        # thread applies it in tick(). Store-only while this provider's engine
        # runs (it paces all fetching); an explicit full refresh still runs a pass.
        state = self.states[pid]
        store_only = False
        try:
            try:
                capture = _Capture(self._sources[pid])
                snap, store_only = _take_worker_snapshot(
                    capture, full=full, has_engine=state.engine is not None
                )
                self._log_usage(snap, pid)
                result = (pid, capture.raw, snap, None)
            except Exception as e:
                # Keep the last good snapshot rather than blanking the provider.
                self._logger.debug("menubar %s snapshot failed", pid, exc_info=True)
                result = (pid, None, None, f"{type(e).__name__}: {e}")
            with self._lock:
                self._results.append(result)
            if result[3] is None and store_only and self.providers[pid].capabilities.plans:
                self._sources[pid].refresh_plans()  # store-only reads never fetch plans
        finally:
            state.refreshing = False

    def _log_usage(self, snap: dict, pid: str) -> None:
        """Log each account's session/weekly limits when they change (de-duped)."""
        for num, email, _active, _display, last_good, *_rest in snap["accounts"]:
            key = _usage_log_key(last_good)
            dedupe = (pid, num)
            if key == (None, None) or self._last_usage_log.get(dedupe) == key:
                continue
            line = format_usage_log(email, last_good)
            if line:
                self._logger.info(line)
                self._last_usage_log[dedupe] = key

    # ---- main-thread tick -----------------------------------------------------
    def tick(self) -> bool:
        """Main thread, about once a second. True when the shell should repaint."""
        with self._lock:
            calls, self._calls = self._calls, []
        for fn, args in calls:
            try:  # one failing call must not drop the rest (an action's reply among them)
                fn(*args)
            except Exception:
                self._logger.exception("menubar main-thread call failed")
        if self._restart_asked:
            self._restart_asked = False
            self._restart_after_update("the new version")
        changed = self._apply_results() or bool(calls)
        stamp = settings_stamp(self.backup_root)
        if stamp != self._quota_stamp:
            self._quota_stamp = stamp
            mode = load_ui_settings(self.backup_root).effective_quota_display
            changed = changed or mode != self.quota_display
            self.quota_display = mode
        note, self._claude_note = self._claude_note, None
        if note is not None:
            ok, message = note
            if ok:
                self.notify(APP, "Claude Code", message)
            else:
                self.alert(APP, message)
            changed = True
        if self._claude_dirty:  # a Claude integration check finished
            self._claude_dirty = False
            changed = True
        if self._update_checked is None or time.monotonic() - self._update_checked > UPDATE_CHECK_S:
            self._update_checked = time.monotonic()
            self._track(self._spawn(self._check_update))
        if self._update_dirty:
            self._update_dirty = False
            changed = True
        self._maybe_retry_daemon_reload()
        for pid in list(self._watch):
            self._detect_active_change(pid)
        for pid in list(self._roster_watch):
            self._detect_roster_change(pid)
        changed |= self._drain_events()
        health = self.health()
        if health != self._last_health:
            self._last_health, changed = health, True
        return changed

    def _apply_results(self) -> bool:
        with self._lock:
            results, self._results = self._results, []
        for pid, raw, snap, error in results:
            state = self.states[pid]
            state.error = error
            if error is None:
                state.snapshot, state.adapted = raw, snap
                self._checked_at = time.time()
        return bool(results)

    def _on_main(self, fn, *args) -> None:
        """Call now on the main thread; from any other thread, queue it for tick()."""
        if threading.current_thread() is threading.main_thread():
            fn(*args)
            return
        with self._lock:
            self._calls.append((fn, args))

    def _detect_active_change(self, pid: str) -> None:
        # Reflect switches from any source within ~1s, refreshing only this
        # provider. Gated on the file's mtime (a stat) so nothing is parsed per tick.
        state = self.states[pid]
        if state.refreshing or state.switcher is None:
            return
        path, changed, last = self._watch[pid]
        mtime = self._mtime(path)
        if mtime == 0.0 or mtime == last:
            return
        self._watch[pid] = (path, changed, mtime)
        if changed(state.adapted or EMPTY_SNAPSHOT):
            self.refresh(pid)

    def _detect_roster_change(self, pid: str) -> None:
        # A CLI alias, enable/disable or standby edit writes only the roster
        # file, which the active-account watch never looks at.
        state = self.states[pid]
        if state.refreshing or state.switcher is None:
            return
        path, last = self._roster_watch[pid]
        mtime = self._mtime(path)
        if mtime != 0.0 and mtime != last:
            self.refresh(pid)

    def health(self) -> tuple[str, bool]:
        claude = self.states.get("claude")
        adapted = (claude.adapted if claude else None) or EMPTY_SNAPSHOT
        return health_label(
            auto_enabled=self._auto_enabled("claude"),
            engine_running=claude is not None and claude.engine is not None,
            usage_age=active_usage_age(adapted),
            refresh_interval=self.settings.refresh_interval,
        )

    def title_provider(self) -> str:
        """menubar.resolve_title_provider over the active accounts."""
        actives = {
            pid: s.adapted["active_usage"]
            for pid, s in self.states.items()
            if s.adapted and s.adapted["active_email"] is not None
        }
        return resolve_title_provider(self.settings.title_provider, actives)

    def title(self, icon: bool = True) -> str:
        pid = self.title_provider()
        state = self.states.get(pid)
        adapted = (state.adapted if state else None) or EMPTY_SNAPSHOT
        return format_title(
            adapted["active_email"],
            adapted["active_usage"],
            self.settings,
            alias=adapted.get("active_alias"),
            attention=self.health()[1],
            icon=icon,
            mode=self.quota_display,
        )

    def title_label(self) -> str:
        """Name of the provider the title shows, for the status item's tooltip."""
        spec = self.providers.get(self.title_provider())
        return spec.label if spec else "ccswap"

    def history(self) -> list[str]:
        try:
            text = self.log_path.read_text(encoding="utf-8")
        except OSError:
            text = ""
        return parse_switch_history(text)

    def payload(self) -> dict:
        return build_payload(self)

    def strategy(self) -> str:
        """Auto-switch strategy from core settings ("best" when unreadable)."""
        try:
            return load_settings(self.backup_root).strategy
        except Exception:
            return "best"

    def threshold(self) -> float:
        """Current auto-switch threshold from core settings (0 when unreadable)."""
        try:
            return load_settings(self.backup_root).threshold
        except Exception:
            return 0

    # ---- auto-switch engines --------------------------------------------------
    def _auto_enabled(self, pid: str) -> bool:
        field = AUTO_FIELDS.get(pid)
        return bool(field and getattr(self.settings, field, False))

    def _supports_engine(self, pid: str) -> bool:
        return (
            pid in self.providers
            and self.providers[pid].capabilities.auto_switch
            and pid in AUTO_FIELDS
            and self.states[pid].switcher is not None
        )

    def _start_engine(self, pid: str) -> None:
        state = self.states[pid]
        if state.engine is not None or not self._supports_engine(pid):
            return
        label = self.providers[pid].label
        try:
            engine = _engine_class(pid)(
                state.switcher,
                load_settings(self.backup_root),
                lambda ev, pid=pid: self._on_engine_event(pid, ev),
                dry_run=False,
            )
        except Exception as e:  # never let a bad start crash the menu bar
            self._logger.warning("%s auto-switch engine failed to start: %s", label, e)
            self.notify(APP, f"{label} auto-switch failed to start", str(e))
            state.engine_failure = str(e)
            return
        state.engine, state.engine_failure = engine, None
        self._engine_threads[pid] = self._spawn(self._run_engine, pid, engine)

    def _run_engine(self, pid: str, engine) -> None:
        # Engine thread. Whatever ends the loop, tell the main thread which
        # engine ended; it decides whether that is still the hosted one.
        error = None
        try:
            engine.run_loop()
        except LockError as e:  # another engine runs this provider
            error = str(e)
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
            self._logger.debug("%s auto-switch engine crashed", pid, exc_info=True)
        finally:
            self._on_engine_event(pid, EngineStoppedEvent(engine, error))

    def _stop_engine(self, pid: str) -> None:
        state = self.states[pid]
        if state.engine is not None:
            state.engine.stop()
            state.engine = None
        state.engine_failure = None

    def _restart_running_engines(self) -> None:
        for pid, state in self.states.items():
            if state.engine is not None:
                self._stop_engine(pid)
                self._start_engine(pid)

    def _on_engine_event(self, pid: str, event) -> None:
        with self._lock:  # engine thread; must not raise
            self._events.append((pid, event))

    def _drain_events(self) -> bool:
        with self._lock:
            events, self._events = self._events, []
        changed = False
        for pid, ev in events:
            state, spec = self.states[pid], self.providers[pid]
            own = "" if pid == "claude" else f"{spec.label} "  # Claude keeps its plain titles
            kind = ev.kind
            if kind == "switch" and not getattr(ev, "dry_run", False):
                title = "Auto-switched account" if not own else f"{own}auto-switched account"
                self.notify(APP, title, ev.human())
                self.refresh(pid)  # reflect the switch promptly
            elif kind == "all-exhausted":
                title = f"All {own}accounts exhausted"
                self.notify(APP, title, ev.human())
            elif kind == "account-quarantined":
                self.notify(APP, "Account quarantined", ev.human())
            elif kind == "waste-warning":
                self.notify(APP, "Quota about to go unused", ev.human(self.quota_display))
            elif kind == "config-warning":
                self.notify(APP, "Configuration warning", ev.human())
            elif kind == "daemon-reload":
                self.notify(APP, f"{own}background server", ev.human())
            elif kind == "codex-restart-needed":
                # Sent on every check while it lasts; say it once in a while.
                if should_surface_engine_error(
                        ev, self._errors_surfaced.setdefault(pid, {}), time.monotonic()):
                    self.notify(APP, notify.event_title(kind, pid), ev.human())
            elif kind in ("spend-active", "spend-increase"):
                self.notify(APP, notify.event_title(kind, pid), ev.human())
            elif kind == "error":
                # A failed tick; the engine retries itself, so say it once per
                # distinct message, then stay quiet for a while.
                surfaced = self._errors_surfaced.setdefault(pid, {})
                if should_surface_engine_error(ev, surfaced, time.monotonic()):
                    self._logger.warning("%sauto-switch %s", own, ev.human())
                    self.notify(APP, f"{own}auto-switch error" if own else "Auto-switch error", ev.human())
            elif kind == "engine-stopped":
                if engine_exit_applies(state.engine, ev.engine):
                    state.engine, state.engine_failure = None, ev.human()
                    self._logger.warning(
                        "%sauto-switch stopped (%s); usage keeps showing but it will "
                        "not switch until restarted", own, state.engine_failure,
                    )
                    self.notify(
                        APP,
                        f"{own}auto-switch stopped" if own else "Auto-switch stopped",
                        f"{state.engine_failure.rstrip('.')}. Open the menu to restart it.",
                    )
                    self.refresh(pid)  # display fetching resumes on its own
            else:
                continue
            changed = True
        return changed

    # ---- Claude Code integrations (statusline, mod) ---------------------------
    def _start_claude_work(self, key: str | None = None, on: bool = False) -> None:
        self._claude_busy = True
        self._track(self._spawn(self._claude_work, key, on))

    def _claude_work(self, key, on) -> None:
        from ccswap.claude_integration import is_enabled, set_enabled

        try:
            if key is not None:
                try:
                    self._claude_note = (True, set_enabled(self.backup_root, key, on))
                except Exception as e:
                    self._claude_note = (False, f"Couldn't change {key}: {e}")
            self._claude_state = {k: is_enabled(k) for k in self._claude_state}
        finally:
            self._claude_busy = False
            self._claude_dirty = True

    # ---- updates --------------------------------------------------------------
    def _check_update(self) -> None:  # worker thread
        from ccswap import __version__
        from ccswap.settings import load_update_settings
        from ccswap.update_check import available_update

        try:
            on = load_update_settings(self.backup_root).check
        except Exception:
            on = False
        latest = available_update(__version__) if on else None
        if latest != self.update:
            self.update, self._update_dirty = latest, True

    def upgrade(self) -> bool:
        """Run the package manager's upgrade (any thread; seconds of network).
        On success the menu bar restarts into the new version from tick()."""
        from ccswap import __version__
        from ccswap.update_check import upgrade_quietly

        self.updating, self._update_dirty = True, True
        try:
            classic = self.settings.style == "classic" or "--classic" in sys.argv
            version, message = upgrade_quietly(__version__, classic=classic)
        finally:
            self.updating, self._update_dirty = False, True
        if version is None:
            self.alert(APP, message)
            return False
        self.update = None
        self.notify(APP, "Updated", message)
        self._on_main(self._restart_after_update, version)
        return True

    def start_upgrade(self) -> bool:
        """The classic menu's entry: upgrade() on a thread so the menu stays live."""
        if self.updating:
            return False
        self.updating, self._update_dirty = True, True
        thread = threading.Thread(target=self.upgrade, name="ccswap-upgrade", daemon=True)
        thread.start()
        self._track(thread)  # a restart's quiesce() waits for the install
        return True

    def request_restart(self) -> None:
        """``ccswap upgrade``'s SIGUSR1: restart on the new build at the next
        tick(), through the same quiesce as an update from the menu. Only a
        flag: the handler can run while the main thread holds ``_lock``."""
        self._restart_asked = True

    def _restart_after_update(self, version: str) -> None:  # main thread
        from ccswap.update_check import install_python

        if self.quiesce():  # nothing mid-way through a credential write
            # The install's interpreter, not the wrapper app's copy: the new
            # start rebuilds the app from the upgraded install and re-execs.
            python = install_python()
            args = ["menubar"]
            if "--classic" in sys.argv:
                args.append("--classic")
            relaunch(python, args)
        self.alert(APP, f"Updated to {version}. Quit and reopen the menu bar to use it.")

    # ---- actions (main thread, or the popover's action thread) ----------------
    def _guard(self, fn) -> bool:
        """Run a switcher action, surfacing ClaudeSwitchError via an alert."""
        try:
            fn()
            return True
        except ClaudeSwitchError as e:
            self.alert(APP, str(e))
            return False

    def _usable(self, pid: str, allowed=True):
        """The provider's switcher when it exists and the capability holds."""
        state = self.states.get(pid)
        if state is None or pid not in self.providers or not allowed:
            return None
        return state.switcher

    def _done(self, pid: str) -> bool:
        self._on_main(self.refresh, pid)  # refresh()'s in-flight guard has one writer: main
        return True

    def switch_to(self, provider_id: str, number: int) -> bool:
        spec = self.providers.get(provider_id)
        sw = self._usable(provider_id, spec and spec.capabilities.switch)
        self.last_switch_note = self.last_note = None
        self.last_switch_changed = True
        if sw is None:
            return False
        # Codex's background-server reload can take a minute: not on this thread.
        kwargs = {"reload_daemon": False} if spec.id == "codex" else {}
        if spec.id == "claude":
            kwargs["json_output"] = True  # how its outcome is returned
        result: dict = {}
        if not self._guard(lambda: _keep(result, sw.switch_to(str(number), **kwargs))):
            return False
        if not self._stayed(spec, result):
            self._notified_switch(spec, sw, result)
        return self._done(provider_id)

    def _stayed(self, spec, result: dict) -> bool:
        """Whether a Claude Code switch returned without switching; says why."""
        if spec.id != "claude" or result.get("switched") is not False:
            return False
        said = [result.get("message") or "Already active.", *(result.get("warnings") or ())]
        if result.get("reason") == "unmanaged-account":
            said[0] = "The current login is not saved yet. Use Add account, then Current login, and switch again."
        self.last_switch_changed = False
        self.last_note = "\n".join(said)
        self.notify(APP, spec.label, self.last_note)
        return True

    def rotate(self, provider_id: str, strategy: str | None) -> bool:
        spec = self.providers.get(provider_id)
        caps = spec.capabilities if spec else None
        ok = caps is not None and caps.switch and caps.strategies and (
            strategy is None or strategy in caps.strategies
        )
        sw = self._usable(provider_id, ok)
        if sw is None:
            return False
        kwargs = {"strategy": strategy}
        if provider_id == "claude":
            kwargs["json_output"] = True  # how its outcome is returned
        if provider_id == "claude" and strategy is not None:
            # like `ccswap switch --strategy`: autoswitch.model steers the usage-aware pick
            models = parse_model_names(load_settings(self.backup_root).model)
            if models:
                kwargs.update(models=models, model_source="autoswitch.model")
        if provider_id == "codex":
            kwargs["reload_daemon"] = False  # reloaded off this thread, below
        self.last_note = None
        self.last_switch_note = None
        before = self._active_number(sw)
        result: dict = {}
        if not self._guard(lambda: _keep(result, sw.switch(**kwargs))):
            return False
        if self._stayed(spec, result):
            return self._done(provider_id)
        after = self._active_number(sw)
        self.last_switch_changed = before is None or after != before
        if self.last_switch_changed:
            self._notified_switch(spec, sw, result)
        else:
            self.last_note = f"{spec.label}: already on the best account ({after})"
        return self._done(provider_id)

    def _notified_switch(self, spec, sw=None, result: dict | None = None) -> None:
        title = "Account switched" if spec.id == "claude" else f"{spec.label} account switched"
        daemon = (result or {}).get("daemon")
        if spec.id == "codex" and (result or {}).get("switched") is False:
            to = (result.get("to") or {}).get("number")
            self.notify(APP, spec.label, f"Already on account {to}." if to else "Already active.")
            return
        if spec.id != "codex" or daemon is None:
            self.notify(APP, title, _restart_note(spec))
            return
        from ccswap.codex_daemon import PENDING

        # The popover reply says the reload is under way; the notification
        # reports how it went, from this switch's own result.
        self.last_switch_note = _restart_note(spec, daemon)
        if daemon != PENDING:
            self.notify(APP, title, self.last_switch_note)
            return
        self._track(self._spawn(self._reload_codex_daemon, sw, title))

    def _reload_codex_daemon(self, sw, title: str) -> None:  # worker thread
        from ccswap.codex_daemon import UNKNOWN, blocking_sessions, reload_after_switch

        backup = getattr(sw, "backup_dir", None)
        try:
            daemon = reload_after_switch(sw.codex_home, backup)
            if backup is not None:
                self._daemon_blockers = blocking_sessions(sw.codex_home, backup)
        except Exception:  # never let a worker die silently
            daemon = UNKNOWN
        self.notify(APP, title, _restart_note(self.providers["codex"], daemon))

    def _maybe_retry_daemon_reload(self) -> None:
        """Main thread: finish a Codex server reload that a running session
        blocked, as soon as that session exits and otherwise now and then. A
        running Codex auto-switch engine does this itself."""
        from ccswap.codex_daemon import process_alive

        state = self.states.get("codex")
        if state is None or state.switcher is None or state.engine is not None:
            return
        if self._daemon_retrying:
            return
        now = time.monotonic()
        exited = bool(self._daemon_blockers) and not any(
            process_alive(pid) for pid in self._daemon_blockers)
        if (not exited and self._daemon_retried is not None
                and now - self._daemon_retried < DAEMON_RETRY_S):
            return
        self._daemon_blockers = []
        self._daemon_retried = now
        self._daemon_retrying = True
        try:
            self._track(self._spawn(self._retry_daemon_reload, state.switcher, exited))
        except Exception:  # no worker: don't block every later retry
            self._daemon_retrying = False
            self._logger.debug("Codex server reload retry not started", exc_info=True)

    def _retry_daemon_reload(self, sw, exited: bool = False) -> None:  # worker thread
        from ccswap.codex_daemon import blocking_sessions, retry_after_exit, retry_pending

        try:
            backup = getattr(sw, "backup_dir", None)
            if backup is None:
                return
            retry = retry_after_exit if exited else retry_pending
            outcome = retry(sw.codex_home, backup)
            self._daemon_blockers = blocking_sessions(sw.codex_home, backup)
            if outcome is not None:
                self.notify(APP, "Codex background server",
                            _restart_note(self.providers["codex"], outcome))
        except Exception:
            self._logger.debug("Codex server reload retry failed", exc_info=True)
        finally:
            self._daemon_retrying = False

    def set_disabled(self, provider_id: str, number: int, disabled: bool) -> bool:
        spec = self.providers.get(provider_id)
        sw = self._usable(provider_id, spec and spec.capabilities.disable)
        if sw is None or not self._guard(lambda: sw.set_account_disabled(str(number), bool(disabled))):
            return False
        return self._done(provider_id)

    def account(self, provider_id: str, number: int):
        """The account last drawn at ``number``, or None."""
        snap = getattr(self.states.get(provider_id), "snapshot", None)
        return next((a for a in snap.accounts if a.number == str(number)), None) if snap else None

    def remove(self, provider_id: str, number: int, shown: dict | None = None) -> bool:
        """``shown`` is the ``AccountSnapshot.row`` the confirmation named."""
        sw = self._usable(provider_id)
        if sw is None:
            return False
        removed = self._guard(lambda: sw.remove_account(str(number), assume_yes=True, shown=shown))
        self._done(provider_id)  # after a refusal too: what was drawn is out of date
        return removed

    def add_login(self, provider_id: str) -> bool:
        """``ccswap add`` (or ``ccswap <provider> add``) for the provider's current login.

        The switcher reports its outcome by printing, which a menu bar never
        shows, so compare the account list before and after and say what happened.
        """
        self.last_note = None
        sw = self._usable(provider_id)
        if sw is None:
            return False
        spec = self.providers[provider_id]
        if spec.capabilities.interactive_add:
            # The sign-in needs a terminal, which a menu bar does not have.
            self.alert(
                APP,
                f"{spec.label} accounts are added with an interactive sign-in. "
                f"Run 'ccswap {provider_id} login' in a terminal.",
            )
            return False
        before = self._accounts_now(sw)
        if not self._guard(sw.add_account):
            return False
        after = self._accounts_now(sw)
        label = self.providers[provider_id].label
        added = [n for n in after if n not in before]
        said = None
        if added:
            said = (f"{label}: account {added[0]} added", after[added[0]])
        else:
            active = self._active_number(sw)
            if active in after:
                said = (f"{label}: already account {active}",
                        f"Saved login refreshed for {after[active]}. "
                        f"To add another account, sign in to it in {label} first.")
        if said:
            self.notify(APP, *said)
        # the popover shows this inline: a notification can go unseen or be blocked
        self.last_note = ". ".join(said) if said else None
        return self._done(provider_id)

    @staticmethod
    def _accounts_now(sw) -> dict[str, str]:
        """Number -> email from the local store, without touching the network."""
        try:
            snap = sw.accounts_snapshot(fetch=set())
        except Exception:  # noqa: BLE001 - only used to word the notification
            return {}
        return {acc.number: acc.email for acc in snap.accounts}

    @staticmethod
    def _active_number(sw) -> str | None:
        try:
            return sw.accounts_snapshot(fetch=set()).active_number
        except Exception:  # noqa: BLE001
            return None

    def add_token(self, email: str, token: str) -> bool:
        """Add a Claude account from a setup-token; the token is never logged."""
        spec = self.providers.get("claude")
        sw = self._usable("claude", spec and spec.capabilities.add_token)
        if sw is None or not hasattr(sw, "add_account_from_token"):
            return False
        if not self._guard(lambda: sw.add_account_from_token(
            token=token.strip(), email=email.strip() or None, slot=None
        )):
            return False
        return self._done("claude")

    def refresh_creds(self) -> bool:
        sw = self._usable("claude")
        if sw is None:
            return False
        if sw._get_current_account() is None:
            self.alert(APP, "No active Claude Code login detected. Log in first.")
            return False
        try:
            sw.add_account(slot=None)
        except CredentialReadError:
            # The Keychain did not answer (locked, or the security call timed
            # out); relaunching from a Terminal is not a fix.
            self.alert(
                APP,
                "Couldn't read the active credential: the Keychain didn't answer "
                "(locked, or the security call timed out). Unlock it or try again "
                "in a moment; `ccswap add` in a Terminal shows the full error.",
            )
            return False
        except ClaudeSwitchError as e:
            self.alert(APP, str(e))
            return False
        return self._done("claude")

    def set_auto(self, provider_id: str, enabled: bool) -> bool:
        if provider_id not in self.states or not self._supports_engine(provider_id):
            return False
        if not self._save_setting(AUTO_FIELDS[provider_id], bool(enabled)):
            return False
        if enabled:
            self._start_engine(provider_id)
        else:
            self._stop_engine(provider_id)
        return True

    def restart_engine(self, provider_id: str) -> bool:
        """Start the engine again (the health row's click, or after a failure)."""
        if provider_id not in self.states or not self._supports_engine(provider_id):
            return False
        self._stop_engine(provider_id)
        self._start_engine(provider_id)
        return True

    def set_threshold(self, pct: float) -> bool:
        try:
            set_setting(self.backup_root, "autoswitch.threshold", str(pct))
        except Exception as e:
            self.alert(APP, f"Couldn't set threshold: {e}")
            return False
        self._restart_running_engines()  # the shared setting applies immediately
        return True

    def set_strategy(self, name: str) -> bool:
        try:
            set_setting(self.backup_root, "autoswitch.strategy", name)
        except Exception as e:
            self.alert(APP, f"Couldn't set strategy: {e}")
            return False
        self._restart_running_engines()  # the shared setting applies immediately
        return True

    def set_quota_display(self, value: str) -> bool:
        return self._save_quota_preference("ui.quotaDisplay", value)

    def toggle_quota_label(self, word: str) -> bool:
        if word not in ("used", "left"):
            return False
        labels = load_ui_settings(self.backup_root).quota_labels
        return self._save_quota_preference("ui.quotaLabels", labels.toggle(word).value)

    def _save_quota_preference(self, key: str, value: str) -> bool:
        try:
            set_setting(self.backup_root, key, value)
        except (ClaudeSwitchError, OSError) as exc:
            self.alert(APP, f"Couldn't save quota display: {exc}")
            return False
        self.quota_display = load_ui_settings(self.backup_root).effective_quota_display
        return True

    def set_display(self, field: str, value) -> bool:
        """title_pct, show_account_name, title_scoped, refresh_interval, title_provider, style, background."""
        is_int = isinstance(value, int) and not isinstance(value, bool)
        valid = {
            "title_pct": lambda: value in TITLE_PCT_CHOICES,
            "show_account_name": lambda: isinstance(value, bool),
            "title_scoped": lambda: isinstance(value, bool),
            "refresh_interval": lambda: is_int and REFRESH_MIN_S <= value <= REFRESH_MAX_S,
            "title_provider": lambda: value == "auto" or value in self.providers,
            "style": lambda: value in STYLE_CHOICES,
            "background": lambda: value in BACKGROUND_CHOICES,
        }.get(field)
        if valid is None or not valid():
            return False  # a bad value from a shell is a bug, not user input to alert about
        if not self._save_setting(field, value):
            return False
        if field == "refresh_interval" and self.on_interval_changed:
            self.on_interval_changed(value)
        return True

    def _save_setting(self, field: str, value) -> bool:
        """Persist first, then apply in memory, so the file and the menu never disagree.

        The file is re-read so a key changed with `ccswap config set` since
        launch keeps that value instead of the copy loaded at start."""
        try:
            candidate = replace(MenuBarSettings.load(self.backup_root), **{field: value})
            candidate.save(self.backup_root)
        except (ClaudeSwitchError, OSError) as e:
            self.alert(APP, f"Couldn't save the setting: {e}")
            return False
        setattr(self.settings, field, value)
        return True

    def set_launch_at_login(self, enabled: bool) -> bool:
        try:
            launch_agent.set_menubar_login(enabled)
        except (ClaudeSwitchError, OSError) as e:
            self.alert(APP, f"Couldn't change Launch at login: {e}")
            return False
        return True

    def toggle_claude_integration(self, key: str) -> bool:
        key = CLAUDE_INTEGRATIONS.get(key, key)
        if key not in self._claude_state or self._claude_busy:
            return False
        if self._claude_state[key] is None:
            return False  # state unknown (still checking, or the check failed): don't guess
        self._start_claude_work(key, not self._claude_state[key])
        return True

    def open_log(self) -> None:
        # Reveal the log in Finder (-R); if it doesn't exist yet, open the dir.
        target = self.log_path if self.log_path.exists() else self.log_path.parent
        subprocess.run(["open", "-R", str(target)], check=False)


_PACE_FIELDS = ("expectedPct", "aheadOfPace", "projectedExhaustionAt", "willLastToReset")


def _blank_passed_windows(row: dict, now: float) -> dict:
    """``row`` with a figure-less ``pct`` for each window whose reset has passed
    (``oauth.window_reset_passed``): the stored figure describes the window
    that ended, so the popover shows ``?`` and the reset time. Pace and run-out
    fields go with it. The window keeps its ``resetsAt``."""
    for window in row.get("windows") or []:
        if oauth.window_reset_passed({"resets_at": window.get("resetsAt")}, now):
            window["pct"] = None
            for key in _PACE_FIELDS:
                window.pop(key, None)
    return row


def _plan(acc, provider_label: str) -> str | None:
    """Short plan name for the card chip: Claude's stored plan record, else a
    label like "Codex Plus" with the provider name dropped."""
    record = acc.subscription_plan
    if isinstance(record, dict) and isinstance(record.get("plan"), dict):
        return subscription.plan_label(record["plan"])
    org = acc.org_name or ""
    if org.startswith(provider_label + " "):
        return org[len(provider_label) + 1:] or None
    return None


def _use_plan_row(plan) -> dict | None:
    """``list --json``'s ``usePlan`` (plus ``why``), or None for no or malformed plan."""
    if not isinstance(plan, dict) or not plan.get("state"):
        return None
    until, unused = plan.get("until"), plan.get("unused_pct")
    return {
        "state": plan["state"],
        "until": iso_utc(until)
        if isinstance(until, (int, float)) else None,
        "unusedPct": round(unused, 1) if isinstance(unused, (int, float)) else None,
        "why": plan.get("why"),
    }


def _account_row(acc, now: float, provider_label: str = "") -> dict:
    entry = acc.usage
    quarantined = entry.sentinel == USAGE_RELOGIN_REQUIRED
    return {
        "number": int(acc.number),
        "email": acc.email,
        "alias": acc.alias or None,
        "active": acc.is_active,
        "disabled": acc.disabled,
        **_blank_passed_windows(usage_row_fields(
            entry.decision_value(),
            usage_fetched_at=entry.fetched_at,
            usage_age_s=entry.age_s,
            last_good_usage=entry.last_good,
            last_error=entry.last_error,
            backoff_until=entry.backoff_until if entry.in_backoff(now) else None,
        ), now),
        "note": (menu_note(SENTINEL_NOTES.get(entry.sentinel, entry.sentinel)) if entry.sentinel
                 else entry.recovery.menu_note if entry.recovery else None),
        "loginNote": oauth.format_login_expiry(acc.login_expires_at, quarantined, now),
        "plan": _plan(acc, provider_label),
        "usePlan": _use_plan_row(acc.use_plan),
    }


def build_payload(controller: MenuBarController) -> dict:
    """The popover's JSON payload (shape in the module docstring)."""
    now = time.time()
    label, attention = controller.health()
    settings = controller.settings
    providers = []
    for pid, spec in controller.providers.items():
        state = controller.states[pid]
        snap = state.snapshot
        section = None
        if snap is not None:
            section = {
                "activeAccountNumber": int(snap.active_number) if snap.active_number else None,
                "accounts": [_account_row(acc, now, spec.label) for acc in snap.accounts],
            }
        caps = spec.capabilities
        entry = provider_entry(spec, section, state.error)
        entry["autoSwitch"] = (
            {
                "enabled": controller._auto_enabled(pid),
                "running": state.engine is not None,
                "failure": state.engine_failure,
            }
            if caps.auto_switch
            else None
        )
        entry["refreshing"] = state.refreshing
        entry["addToken"] = bool(
            caps.add_token and hasattr(state.switcher, "add_account_from_token")
        )
        entry["addCommand"] = f"ccswap {pid} login" if caps.interactive_add else None
        providers.append(entry)
    return {
        "schemaVersion": PAYLOAD_SCHEMA_VERSION,
        "lastCheckedAt": controller._checked_at,
        "health": {"label": label, "attention": attention},
        "title": {
            "setting": settings.title_provider,
            "resolved": controller.title_provider(),
            "text": controller.title(icon=False),
        },
        "settings": {
            "style": settings.style,
            "background": settings.background,
            "titleProvider": settings.title_provider,
            "titlePct": settings.title_pct,
            "quotaDisplay": controller.quota_display.direction.value,
            "quotaLabels": controller.quota_display.labels.value,
            "showAccountName": settings.show_account_name,
            "titleScoped": settings.title_scoped,
            "refreshInterval": settings.refresh_interval,
            "launchAtLogin": launch_agent.menubar_login_status(),
            "threshold": controller.threshold(),
            "strategy": controller.strategy(),
            "claudeIntegrations": {
                short: bool(controller._claude_state.get(key))
                for short, key in CLAUDE_INTEGRATIONS.items()
            },
        },
        "history": controller.history(),
        "providers": providers,
        "update": {"version": controller.update, "busy": controller.updating} if controller.update else None,
    }
