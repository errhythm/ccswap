"""Live auto-switch screen: the active provider's engine, visualized.

Runs :class:`AutoSwitchEngine` in a thread worker and renders its typed
events. Opens in **dry-run**, since opening a view must never start switching
accounts on its own: going live is an explicit, confirmed action, or the
``ccswap tui --auto`` flag. The engine's own state file semantics make it safe
to run alongside an external ``ccswap auto`` process.

The active account's full card sits on top (same widget as the dashboard's
panel, with the threshold tick); this screen adds the engine badge, the
ranked switch candidates, and the decision log. While it is up, the app's
snapshot poller runs store-only: the engine is the only fetcher.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen, Screen
from textual.widgets import Label, RichLog, Static
from textual.worker import WorkerState

from ccswap.autoswitch import (
    AutoSwitchEngine,
    AutoSwitchEvent,
    binding_pct,
    weekly_capped,
)
from ccswap.codex_autoswitch import CodexAutoSwitchEngine, _codex_gates
from ccswap.i18n import localize_bindings, mark
from ccswap.models import AccountsSnapshot
from ccswap.oauth import window_reset_passed
from ccswap.settings import (
    SETTING_SPECS,
    effective_model_names,
    gate_thresholds,
    load_settings,
    parse_model_names,
    parse_model_thresholds,
    parse_window_selection,
    weekly_cap_map,
)
from ccswap.snapshot_source import aged
from ccswap.tui import data, overview
from ccswap.tui.modals import ConfirmModal
from ccswap.tui.overview import HeaderBar, spend_text, update_static
from ccswap.quota_display import QuotaDirection, QuotaDisplay
from ccswap.tui.theme import Palette
from ccswap.tui.widgets import AccountsPanel, CswapFooter

if TYPE_CHECKING:
    from ccswap.tui.app import CswapApp

STRATEGIES = ("best", "consume-first")
_STRATEGY_LABELS = {"best": mark("Best"), "consume-first": mark("Consume first")}

# How long the event log gathers routine events before it writes them.
LOG_DELAY_S = 0.3

_EVENT_ROLES = {
    "switch": "accent",
    "error": "sev_warn",
    "account-quarantined": "sev_warn",
    "relogin-required": "sev_warn",
    "waste-warning": "sev_warn",
    "codex-restart-needed": "sev_warn",
    "all-exhausted": "sev_crit",
}
_QUIET_KINDS = {"poll", "no-switch", "sleep", "account-unquarantined"}


def event_text(
    event: AutoSwitchEvent, *, palette: Palette = Palette.DARK, mask: bool = False, mode: QuotaDisplay = QuotaDisplay(),
) -> Text:
    """Log line for one engine event, styled like the CLI's human renderer.

    ``mask`` redacts mailboxes in the human line only. The engine's own
    ``human()`` stays intact for the CLI.
    """
    role = _EVENT_ROLES.get(event.kind)
    if role is not None:
        style = getattr(palette, role)
    else:
        style = palette.muted if event.kind in _QUIET_KINDS else palette.foreground
    body = event.human(mode)
    if mask:
        body = data.mask_emails_in_text(body)
    text = Text()
    text.append(f"{data.clock_stamp()}  ", style=palette.muted)
    text.append(body, style=style)
    return text



def current_windows(last_good: dict | None) -> dict | None:
    """``last_good`` without the windows whose reset has passed, per-model
    (``scoped``) ones included: their figures describe windows that ended.
    With none left, ``binding_pct`` reads the account as unknown."""
    if not isinstance(last_good, dict):
        return last_good
    out = {k: v for k, v in last_good.items() if not window_reset_passed(v)}
    if isinstance(out.get("scoped"), list):
        out["scoped"] = [w for w in out["scoped"] if not window_reset_passed(w)]
    return out

class AutoScreen(Screen):
    BINDINGS = [
        Binding("l", "toggle_live", mark("Go live / dry-run")),
        Binding("t", "adjust_threshold", mark("Threshold")),
        Binding("s", "toggle_strategy", mark("Strategy")),
        Binding("left", "threshold_step(-1)", mark("-1%"), show=False),
        Binding("right", "threshold_step(1)", mark("+1%"), show=False),
        Binding("enter", "adjust_done", mark("Done")),
        Binding("escape,q", "back", mark("Back")),
    ]

    app: "CswapApp"

    def __init__(self, provider: str, *, start_live: bool = False) -> None:
        super().__init__()
        self.provider = provider
        self._start_live = start_live
        self._engine: AutoSwitchEngine | CodexAutoSwitchEngine | None = None
        self._settings = None
        # ``t`` opens ThresholdAdjustModal. The shared threshold stays
        # session-only (never written; unmount restores the file value).
        # 5h, weekly, and Fable are real gates and are saved as they change.
        # ``_configured_threshold`` is the mount-time file value the screen
        # reverts to on exit; ``_entry_*`` is the value when adjust mode was
        # entered (wake/log only on a net change).
        self._adjusting = False
        self._adjust_index = 0
        self._configured_threshold: float | None = None
        self._entry_threshold: float | None = None
        self._entry_gates: tuple[float | None, float | None, str | None] = (
            None,
            None,
            None,
        )
        # Notes and events, so toggling the mask can redraw the log. The
        # engine does not keep a transcript of its own.
        self._log_items: list[tuple[str, str | AutoSwitchEvent]] = []
        self._log_unwritten = 0  # how many of them, at the end, wait for the timer

    def compose(self) -> ComposeResult:
        yield HeaderBar(tab=self.provider)
        yield AccountsPanel(
            show_minis=False,
            provider=self.provider,
            id="auto-active-panel",
        )
        with Vertical(id="auto-top"):
            with Horizontal(id="auto-title-row"):
                yield Static(
                    self.app.gettext(" DRY-RUN "), id="mode-badge", classes="dry"
                )
                yield Static("", id="auto-summary")
            yield Static("", id="candidates")
        yield RichLog(id="event-log", highlight=False, markup=False, wrap=True)
        yield CswapFooter()

    # -- lifecycle ----------------------------------------------------------

    def on_mount(self) -> None:
        localize_bindings(self, self.app.gettext)
        self.app.set_store_only(self.provider, True)
        switcher = self.app.switcher_for(self.provider)
        self._settings = load_settings(switcher.backup_dir)
        # The bar tick everywhere reads app.threshold_pct, loaded once at app
        # startup — sync it to the fresh file value so bars and engine agree,
        # and remember that value: unmount restores it (only the session
        # adjustment reverts, not this correction).
        self._configured_threshold = self._settings.threshold
        self.app.threshold_pct = self._settings.threshold
        self._update_summary()
        self.watch(self.app, "snapshots", self._on_snapshots)
        self.watch(self.app, "refresh_status", lambda _s: self._update_summary())
        self.watch(self.app, "theme", self._on_theme_change)
        self.watch(self.app, "mask_accounts", self._on_display_change)
        self.watch(self.app, "quota_display", self._on_display_change, init=False)
        # A limit resets and a reading ages without a new snapshot.
        self.set_interval(30.0, lambda: self._on_snapshots(self.app.snapshots))
        # LIVE only for `ccswap tui --auto`: the flag is the consent, for that
        # launch alone. Every later visit from the menu asks again.
        self._start_engine(dry_run=not self._start_live)

    def on_unmount(self) -> None:
        if self._engine is not None:
            self._engine.stop()
        # A session threshold must not outlive the engine it steered: unpin
        # the poll planner and put the bar tick back on the file value.
        self.app.switcher_for(self.provider).clear_poll_policy_inputs()
        if self._configured_threshold is not None:
            self.app.threshold_pct = self._configured_threshold
        self.app.set_store_only(self.provider, False)

    def _on_theme_change(self, _theme: str) -> None:
        self._update_summary()
        self._update_badge()
        snap = self.app.snapshots[self.provider]
        if snap is not None:
            self._on_snapshot(snap)

    def action_back(self) -> None:
        if self._adjusting:
            self._end_adjust()
            return
        self.app.pop_screen()

    # -- threshold adjust mode ------------------------------------------------

    def check_action(self, action: str, parameters: tuple) -> bool | None:
        if action in ("threshold_step", "adjust_done") and not self._adjusting:
            return False  # hidden and inert until adjust mode is armed
        if action == "toggle_strategy" and self._adjusting:
            return False
        return True

    def _adjust_categories(self) -> tuple[tuple[str, str], ...]:
        """Rows in the adjust popup. Codex has no per-window gates."""
        if self.provider != "claude":
            return (("all", self.app.gettext("threshold")),)
        return (
            ("all", self.app.gettext("threshold")),
            ("5h", "5h"),
            ("7d", "7d"),
            ("fable", "Fable"),
        )

    def _selected_gate(self) -> str:
        categories = self._adjust_categories()
        return categories[self._adjust_index % len(categories)][0]

    def action_adjust_threshold(self) -> None:
        if self._adjusting:
            # ``t`` toggles. The popup owns the key while it is up; this is
            # the path when adjust mode is armed without a modal.
            self._end_adjust()
            return
        self._adjusting = True
        self._adjust_index = 0
        self._entry_threshold = self._settings.threshold
        self._entry_gates = (
            self._settings.threshold_5h,
            self._settings.threshold_7d,
            self._settings.model_thresholds,
        )
        self._update_summary()
        self.refresh_bindings()
        self.app.push_screen(ThresholdAdjustModal(self), self._on_adjust_dismiss)

    def _on_adjust_dismiss(self, _result: None) -> None:
        if self._adjusting:
            self._end_adjust()

    def action_adjust_done(self) -> None:
        if self._adjusting:
            self._end_adjust()

    def move_adjust_category(self, delta: int) -> None:
        count = len(self._adjust_categories())
        self._adjust_index = (self._adjust_index + delta) % count

    def action_threshold_step(self, delta: float) -> None:
        if not self._adjusting:
            return
        self._step_selected(-delta if self.app.quota_display.direction == QuotaDirection.REMAINING else delta)

    def clear_selected_gate(self) -> None:
        """Return the selected 5h/7d/Fable gate to the shared threshold."""
        key = self._selected_gate()
        if key == "all":
            return
        self._set_gate(key, None)

    def _step_selected(self, delta: float) -> None:
        key = self._selected_gate()
        if key == "all":
            spec = SETTING_SPECS["autoswitch.threshold"]
            value = min(spec.hi, max(spec.lo, self._settings.threshold + delta))
            self._set_threshold(value)
            return
        spec = SETTING_SPECS["autoswitch.threshold5h"]
        current = self._explicit_gate(key)
        base = self._settings.threshold if current is None else current
        value = round(min(spec.hi, max(spec.lo, base + delta)), 1)
        self._set_gate(key, value)

    def _explicit_gate(self, key: str) -> float | None:
        if key == "5h":
            return self._settings.threshold_5h
        if key == "7d":
            return self._settings.threshold_7d
        for name, pct in parse_model_thresholds(self._settings.model_thresholds):
            if name.lower() == "fable":
                return pct
        return None

    def _set_gate(self, key: str, value: float | None) -> None:
        """Persist one gate and point the running engine at it."""
        if self._explicit_gate(key) == value:
            return
        if key == "5h":
            self.app.apply_window_gate("5h", value)
            self._settings = replace(self._settings, threshold_5h=value)
        elif key == "7d":
            self.app.apply_window_gate("7d", value)
            self._settings = replace(self._settings, threshold_7d=value)
        else:
            self.app.apply_fable_gate(value)
            self._settings = replace(
                self._settings, model_thresholds=self.app._model_thresholds
            )
        self._sync_engine_settings()
        self._update_summary()

    def _sync_engine_settings(self) -> None:
        engine = self._engine
        if engine is None:
            return
        engine.apply_gates(self._settings)

    def adjust_menu_text(self) -> Text:
        palette = Palette.from_theme(self.app.current_theme)
        text = Text()
        categories = self._adjust_categories()
        selected = self._adjust_index % len(categories)
        for index, (key, label) in enumerate(categories):
            style = palette.accent if index == selected else palette.foreground
            mark = "▸" if index == selected else " "
            text.append(f"{mark} {label:<12}{self._format_gate(key)}\n", style=style)
        return text

    def _format_gate(self, key: str) -> str:
        if key == "all":
            label = self.app.quota_display.switch_point(self._settings.threshold)
            if self._settings.threshold != self._configured_threshold:
                label += self.app.gettext("  session")
            return label
        value = self._explicit_gate(key)
        if value is None:
            return self.app.gettext("inherit ({threshold})").format(
                threshold=self.app.quota_display.switch_point(self._settings.threshold)
            )
        return self.app.quota_display.switch_point(value)

    def _end_adjust(self) -> None:
        self._adjusting = False
        self._update_summary()
        self.refresh_bindings()
        threshold_changed = self._settings.threshold != self._entry_threshold
        gates_changed = self._entry_gates != (
            self._settings.threshold_5h,
            self._settings.threshold_7d,
            self._settings.model_thresholds,
        )
        if not threshold_changed and not gates_changed:
            return  # no net change: nothing to announce, no tick to force
        if self._engine is not None:
            self._engine.wake()  # show a decision at the new value now
        if threshold_changed and not gates_changed:
            self._log_note(
                self.app.gettext(
                    "— threshold set to {threshold} for this session —"
                ).format(threshold=self.app.quota_display.switch_point(self._settings.threshold))
            )
            return
        parts = []
        if threshold_changed:
            parts.append(
                self.app.gettext("threshold {percentage} (session)").format(
                    percentage=self.app.quota_display.switch_point(self._settings.threshold)
                )
            )
        for key, label in self._adjust_categories():
            if key == "all":
                continue
            parts.append(f"{label} {self._format_gate(key)}")
        self._log_note("— " + " · ".join(parts) + " —")

    def _set_threshold(self, value: float) -> None:
        if value == self._settings.threshold:
            return
        self._settings = replace(self._settings, threshold=value)
        if self._engine is not None:
            self._engine.apply_threshold(value)
        self.app.threshold_pct = value
        self.query_one("#auto-active-panel", AccountsPanel).refresh()
        self._update_summary()

    def _update_summary(self) -> None:
        palette = Palette.from_theme(self.app.current_theme)
        text = Text()
        # Leading: a narrow header drops this note, and a narrow row clips its end.
        if self.app.refresh_status:
            text.append(f"{self.app.refresh_status} · ", style=palette.sev_warn)
        text.append(self.app.gettext("auto-switch"))
        mode = self.app.quota_display
        text.append(
            self.app.gettext(" · threshold {percentage}").format(percentage=mode.switch_point(self._settings.threshold)),
            style=palette.accent if self._adjusting else "",
        )
        weekly = self._settings.threshold_7d
        if self.provider == "codex" and self._settings.codex_threshold is not None:
            weekly = self._settings.codex_threshold  # Codex's own weekly gate
        gates = (
            ("5h", self._settings.threshold_5h), ("7d", weekly),
            *parse_model_thresholds(self._settings.model_thresholds),
        )
        overrides = " ".join(f"{name} {mode.switch_point(pct)}" for name, pct in gates if pct is not None)
        if overrides:
            text.append(" · " + overrides)
        if self._settings.threshold != self._configured_threshold:
            text.append(self.app.gettext(" (session)"), style=palette.muted)
        text.append(
            self.app.gettext(" · strategy {name}").format(
                name=self.app.gettext(_STRATEGY_LABELS[self._settings.strategy])
            )
        )
        text.append(
            self.app.gettext(" · poll every {interval_seconds:.0f}s").format(
                interval_seconds=self._settings.interval_seconds
            )
        )
        if self.app.mask_accounts:
            text.append(self.app.gettext(" · masked"), style=palette.muted)
        if self._adjusting:
            text.append(
                self.app.gettext("   ↑↓ category · ←→ ±1% · enter done"),
                style=palette.muted,
            )
        update_static(self.query_one("#auto-summary", Static), text)

    # -- strategy (#587) ------------------------------------------------------

    def action_toggle_strategy(self) -> None:
        index = STRATEGIES.index(self._settings.strategy)
        self.set_strategy(STRATEGIES[(index + 1) % len(STRATEGIES)])

    def set_strategy(self, name: str) -> None:
        """Save ``autoswitch.strategy`` (as ``ccswap config set`` does) and hand
        the running engine the new settings; both engines read
        ``settings.strategy`` every tick, so no restart is needed."""
        if name not in STRATEGIES or name == self._settings.strategy:
            return
        self.app.apply_strategy(name)
        saved = load_settings(self.app.switcher_for(self.provider).backup_dir).strategy
        self._settings = replace(self._settings, strategy=name)
        if self._engine is not None:
            self._engine.apply_gates(self._settings)
            self._engine.wake()
        self._update_summary()
        self._log_note(
            self.app.gettext("— strategy → {name} ({state}) —").format(
                name=name,
                state=self.app.gettext("saved" if saved == name else "not saved"),
            )
        )

    # -- engine -------------------------------------------------------------

    def _start_engine(self, *, dry_run: bool) -> None:
        engine_type = (
            AutoSwitchEngine if self.provider == "claude" else CodexAutoSwitchEngine
        )
        engine = engine_type(
            self.app.switcher_for(self.provider),
            self._settings,
            self._emit_from_thread,
            dry_run=dry_run,
        )
        self._engine = engine
        self._engine_worker = self.run_worker(
            engine.run_loop,
            thread=True,
            group="engine",
            exit_on_error=False,
            name=f"auto-engine-{'dry' if dry_run else 'live'}",
        )
        self._update_badge()
        self._log_note(
            self.app.gettext("— engine started: DRY-RUN (watching only) —")
            if dry_run
            else self.app.gettext("— engine started: LIVE (will switch accounts) —")
        )

    def _emit_from_thread(self, event: AutoSwitchEvent) -> None:
        """Engine ``on_event`` callback — runs on the worker thread."""
        try:
            self.app.call_from_thread(self._on_engine_event, event)
        except Exception:
            # App/screen tearing down mid-tick; the event has nowhere to go.
            pass

    def _on_engine_event(self, event: AutoSwitchEvent) -> None:
        if not self.is_attached:
            return
        self._log_items.append(("event", event))
        # A write lays out the whole screen, and an ordinary tick sends two events.
        if not self._log_unwritten:
            self.set_timer(LOG_DELAY_S, self._write_log_events)
        self._log_unwritten += 1
        if event.kind not in _QUIET_KINDS:
            self._write_log_events()
        if event.kind == "switch":
            self.app.request_refresh(self.provider)

    def _write_log_events(self) -> None:
        waiting, self._log_unwritten = self._log_unwritten, 0
        for item in self._log_items[len(self._log_items) - waiting:]:
            self._write_log_item(item)

    def _log_note(self, note: str) -> None:
        self._write_log_events()  # keep the order
        item: tuple[str, str | AutoSwitchEvent] = ("note", note)
        self._log_items.append(item)
        self._write_log_item(item)

    def _write_log_item(self, item: tuple[str, str | AutoSwitchEvent]) -> None:
        if not self.is_mounted:
            return
        palette = Palette.from_theme(self.app.current_theme)
        kind, payload = item
        log = self.query_one("#event-log", RichLog)
        if kind == "note":
            log.write(Text(str(payload), style=palette.muted))
            return
        assert isinstance(payload, AutoSwitchEvent)
        log.write(event_text(payload, palette=palette, mask=self.app.mask_accounts, mode=self.app.quota_display))

    def _repaint_log(self) -> None:
        if not self.is_mounted:
            return
        log = self.query_one("#event-log", RichLog)
        self._log_unwritten = 0
        log.clear()
        for item in self._log_items:
            self._write_log_item(item)

    def _on_display_change(self) -> None:
        self._update_summary()
        self._on_snapshot(self.app.snapshots[self.provider])
        self._repaint_log()

    def action_toggle_live(self) -> None:
        if self._engine is None:  # stopped by an error: watch again first
            self._start_engine(dry_run=True)
            return
        if self._engine.dry_run:
            self.app.push_screen(
                ConfirmModal(
                    self.app.gettext(
                        "Go live? ccswap will switch your active account automatically when the threshold is reached.\n\n(Same behavior as the provider's `ccswap auto` command.)"
                    ),
                    title=self.app.gettext("Go live"),
                    yes_label=self.app.gettext("Go live"),
                ),
                self._on_live_confirm,
            )
        else:
            self._restart_engine(dry_run=True)

    def _on_live_confirm(self, confirmed: bool | None) -> None:
        if confirmed:
            self._restart_engine(dry_run=False)

    def _restart_engine(self, *, dry_run: bool) -> None:
        if self._engine is not None:
            self._engine.stop()
        self._start_engine(dry_run=dry_run)

    def on_worker_state_changed(self, event) -> None:
        """An engine that ended in an error (another engine holds the
        provider, say) no longer runs: the badge and log stop saying it does.
        The app's own handler shows the error."""
        if event.state is WorkerState.ERROR and event.worker is getattr(self, "_engine_worker", None):
            self._engine = self._engine_worker = None
            self._update_badge()
            self._log_note(self.app.gettext("— engine stopped —"))

    def _update_badge(self) -> None:
        badge = self.query_one("#mode-badge", Static)
        if self._engine is None:
            badge.update(self.app.gettext(" STOPPED "))
            badge.set_classes("dry")
        elif not self._engine.dry_run:
            badge.update(self.app.gettext(" LIVE "))
            badge.set_classes("live")
        else:
            badge.update(self.app.gettext(" DRY-RUN "))
            badge.set_classes("dry")

    # -- candidates -----------------------------------------------------------

    def _on_snapshot(self, snap: AccountsSnapshot | None) -> None:
        if snap is None:
            return
        update_static(
            self.query_one("#candidates", Static),
            self._candidates_text(snap, active_number=snap.active_number),
        )

    def _on_snapshots(self, snapshots: dict[str, AccountsSnapshot | None]) -> None:
        self._on_snapshot(snapshots[self.provider])

    def _candidates_text(
        self, snap: AccountsSnapshot, active_number: str | None
    ) -> Text:
        """Switch targets ranked by remaining headroom (best first)."""
        # Same window set as the engine (autoswitch.model and
        # autoswitch.windows included), so the displayed ranking can never
        # disagree with the account it picks.
        palette = Palette.from_theme(self.app.current_theme)
        claude = self.provider == "claude" and self._settings is not None
        if claude:
            models = effective_model_names(self._settings)
            overrides = gate_thresholds(self._settings).overrides
        else:
            models = parse_model_names(self._settings.model) if self._settings else ()
            # The Codex engine's own gates, codexThreshold included.
            overrides = _codex_gates(self._settings, self.provider) if self._settings else {}
        windows = (
            parse_window_selection(self._settings.windows)
            if self._settings
            else ("5h", "7d")
        )
        # Claude's weekly caps, as the engine applies them (``_decision_usage``).
        caps = weekly_cap_map(self._settings.weekly_caps) if claude else {}
        ranked: list[tuple[float, str]] = []  # (sort key: pct used, number)
        lines: dict[str, Text] = {}
        for acc in snap.accounts:
            if acc.number == active_number or not acc.switchable:
                continue
            pct = binding_pct(
                weekly_capped(current_windows(acc.usage.last_good), caps.get(str(acc.number))),
                models,
                windows,
                gate_thresholds=overrides or None,
                default_threshold=self._settings.threshold if overrides else None,
            )
            entry = Text()
            entry.append(f"\n  {acc.number:>2}  ", style=palette.foreground)
            entry.append(
                data.present_email(acc.email, mask=self.app.mask_accounts),
                style=palette.foreground,
            )
            if acc.usage.sentinel is not None:
                entry.append(
                    f"  {data.sentinel_label(acc.usage.sentinel)}", style=palette.muted
                )
                key = 998.0
            elif pct is None:
                spend = spend_text(aged(acc, overview.clock()), palette, self.app.quota_display)
                if spend:
                    entry.append("  ").append(spend)
                else:
                    entry.append(self.app.gettext("  usage unknown"), style=palette.muted)
                key = 999.0
            else:
                mode = self.app.quota_display
                entry.append("  " + mode.label(pct, width=3), style=palette.severity(pct))
                key = pct
            # The engine skips disabled slots, so ranking one by headroom names
            # a target it will never take. Mark and sink it instead of hiding.
            if acc.disabled:
                entry.append(self.app.gettext("  (disabled)"), style=palette.muted)
                key = 1000.0
            ranked.append((key, acc.number))
            lines[acc.number] = entry

        text = Text()
        text.append(self.app.gettext("Next best"), style=palette.muted)
        if not ranked:
            text.append(
                self.app.gettext("\n  no other switchable accounts"),
                style=palette.muted,
            )
            return text
        for _pct, number in sorted(ranked):
            text.append(lines[number])
        return text


class ThresholdAdjustModal(ModalScreen[None]):
    """Popup for the auto-switch view: ↑↓ picks a gate, ←→ nudges it by 1%.

    The shared threshold is session-only. 5h, weekly, and Fable are saved.
    Backspace returns a gate to inherit. Enter, Esc, or ``t`` closes.
    """

    BINDINGS = [
        Binding("left", "step(-1)", show=False),
        Binding("right", "step(1)", show=False),
        Binding("up", "category(-1)", show=False),
        Binding("down", "category(1)", show=False),
        Binding("backspace,delete", "inherit", show=False),
        Binding("enter,escape,t", "close", show=False),
    ]

    def __init__(self, host: AutoScreen) -> None:
        super().__init__()
        self._host = host

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-box"):
            yield Label(self.app.gettext("Adjust thresholds"), classes="modal-title")
            yield Static("", id="adjust-body")
            yield Static(
                self.app.gettext("↑↓ category    ←→ ±1%    ⌫ inherit    enter done"),
                classes="modal-hint",
            )

    def on_mount(self) -> None:
        localize_bindings(self, self.app.gettext)
        self._redraw()

    def _redraw(self) -> None:
        self.query_one("#adjust-body", Static).update(self._host.adjust_menu_text())

    def action_step(self, delta: float) -> None:
        self._host.action_threshold_step(delta)
        self._redraw()

    def action_category(self, delta: int) -> None:
        self._host.move_adjust_category(delta)
        self._redraw()

    def action_inherit(self) -> None:
        self._host.clear_selected_gate()
        self._redraw()

    def action_close(self) -> None:
        self.dismiss(None)
