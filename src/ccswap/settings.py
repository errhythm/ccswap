"""Tool settings persisted at ``<backup_root>/settings.json``.

One versioned JSON file for user-tunable ccswap preferences, written
atomically with the backup dir's 0600/0700 modes. v1 carries the
``autoswitch``, ``ui``, ``run``, ``updates``, ``usage`` and ``credentials``
sections, plus ``claude`` (the statusline saved by ``claude_integration``);
other sections can be added additively.
Unknown keys (future fields, other tools' experiments) survive a round trip.

``settings.local.json`` beside it is opt-in: once someone creates it, it
overrides ``settings.json`` (a section present in both merges key by key, local
wins; any other value is replaced) and takes every write, so a version-controlled
``settings.json`` is left alone. ``settings_write_path`` names the file a write
lands in.

Reading is forgiving — a missing or corrupt file yields defaults with a logged
warning, never a crash — so a bad hand edit degrades to default behavior.
A key nothing reads (a typo, or a key from another version) is kept in the
file but changes nothing. ``unrecognized_keys`` finds those: `cswap config`
lists them and the auto-switch loop logs them as it starts.
"""

from __future__ import annotations

import dataclasses
import difflib
import json
import logging
import math
import os
import sys
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from ccswap.exceptions import ConfigError
from ccswap.fsutil import atomic_write_text, publish_target
from ccswap.locking import FileLock
from ccswap.quota_display import QuotaDirection, QuotaDisplay, QuotaLabels, quota_display_override

SETTINGS_SCHEMA_VERSION = 1
SETTINGS_FILENAME = "settings.json"
LOCAL_SETTINGS_FILENAME = "settings.local.json"

_logger = logging.getLogger("ccswap")


@dataclass(frozen=True)
class AutoSwitchSettings:
    """Policy knobs for the auto-switch engine (``cswap auto``).

    ``threshold`` is the default gate: a window at or above it makes the
    engine look for a better account. 90 rather than 95 leaves margin for
    the macOS ~30s Keychain pickup tail and for heavy subagent turns burning
    past the mark before a swap lands. Optional per-gate overrides
    (``threshold_5h``, ``threshold_7d``, ``model_thresholds``) replace that
    number for one window only — any gate tripping switches, so Fable can
    leave earlier than the 5-hour window. A proactive candidate must itself
    sit below every gate (never land somewhere that re-triggers next tick)
    and beat the active account by at least ``hysteresis_pct``, so two
    accounts hovering at the line never ping-pong while a strictly better
    account is always taken.
    """

    threshold: float = 90.0
    # Upstream's switch line for the 7-day window and every per-model window.
    # Here an alias below the specific gates: threshold_7d / model_thresholds
    # win where set. None = ``threshold`` (see ``gate_thresholds``).
    weekly_threshold: float | None = None
    interval_seconds: float = 60.0
    cooldown_seconds: float = 300.0
    hysteresis_pct: float = 10.0
    strategy: str = "best"  # "best" (most headroom) or "consume-first" (soonest weekly reset)
    include_api_key_accounts: bool = False
    unhealthy_ticks: int = 3
    # Comma-separated model display name(s) (e.g. "Fable" or "Fable,Opus"),
    # or "all" for every scoped window an account reports. Each named model's
    # per-model weekly limit is folded into the binding window, so the engine
    # switches off an account whose model quota is exhausted even while its
    # 5h/7d windows still have headroom. None = account-wide 5h/7d only
    # (default).
    model: str | None = None
    # Which of Claude's two account-wide windows bind the switch decision:
    # "both" (default, unchanged), "5h" (ignore the weekly window entirely —
    # for someone happy to run their weekly quota all the way down), or "7d"
    # (ignore the rolling session window, switch only on the weekly one).
    windows: str = "both"
    # Optional per-gate thresholds. None inherits ``threshold``. Any one gate
    # at or over its own number triggers a switch, so the session window, the
    # weekly window, and a model like Fable can each have their own wall.
    threshold_5h: float | None = None
    threshold_7d: float | None = None
    # Codex's Weekly gate on its own. None uses threshold_7d, which is tuned
    # for Claude's two windows; Antigravity keeps threshold_7d either way.
    codex_threshold: float | None = None
    # "Fable=40" or "Fable=40,Opus=70". Named models become gates even when
    # absent from ``model``; a model listed in ``model`` without an entry
    # here still uses ``threshold``.
    model_thresholds: str | None = None
    # "3=60": slot 3 counts as full once its 7d window reaches 60%, for an
    # account you share or borrow. Decisions only; the display keeps 60%.
    weekly_caps: str | None = None
    # Real, quota-consuming Haiku requests; deliberately opt-in.
    warmup_five_hour: bool = False
    # Real, quota-consuming Codex requests; separate so Claude-only users
    # never spend Codex quota.
    codex_warmup: bool = False
    # Refresh the active Claude login this many minutes before its access
    # token expires, so parallel Claude Code sessions never reach their own
    # refresh window together. None = off (Claude Code refreshes as before).
    refresh_ahead_minutes: float | None = None
    # Email of the preferred account. Auto-switch returns to it once it is
    # below every gate by ``hysteresis_pct`` and never proactively leaves it
    # while it is below its gates. None = no preferred account.
    home_account: str | None = None
    # Account to move to once every account is spent, while it has extra-usage
    # credits left. Stored like ``home_account``. None = off.
    credit_fallback: str | None = None
    # Allow creditFallback to park on an account with unlimited (uncapped)
    # extra-usage spend. Off by default so paid overage never runs uncapped.
    credit_fallback_allow_unlimited: bool = False
    # Also switch the shared Antigravity login from ``ccswap auto``, using the
    # same threshold, gates, cooldown and strategy on its Gemini quota.
    # Opt-in like Codex auto-switching.
    antigravity: bool = False
    # Also run the Codex engine from ``ccswap auto``: keeps Codex usage
    # snapshots fresh for ``ccswap codex check`` and alerts on credit spend.
    codex_auto: bool = False
    # Real, quota-consuming Antigravity prompts; deliberately opt-in.
    antigravity_warmup: bool = False


@dataclass(frozen=True)
class UiSettings:
    """Appearance preferences (``ui`` section). ``theme`` selects the TUI/CLI
    color theme; ``auto`` follows terminal-background detection. ``mask``
    redacts account emails and organization names in the TUI, the Claude Code mod
    and the statusline. ``org_tag`` picks when listings draw the ``[org]`` tag:
    ``on``, ``off``, or ``auto`` (only on accounts sharing an email with another
    managed account)."""

    theme: str = "auto"
    view: str = "combined"
    mask: bool = False
    star_prompt: bool = True
    org_tag: str = "auto"
    usage_bars: bool = True
    quota_display: QuotaDirection = QuotaDirection.USED
    quota_labels: QuotaLabels = QuotaLabels.LEFT

    @property
    def effective_quota_display(self) -> QuotaDisplay:
        return QuotaDisplay(
            quota_display_override.get() or self.quota_display, self.quota_labels, self.usage_bars
        )


@dataclass(frozen=True)
class CredentialSettings:
    """Credential storage preferences (``credentials`` section). ``backend``
    selects automatic platform routing or an explicit file-only backend."""

    backend: str = "auto"


@dataclass(frozen=True)
class ClaudeIntegrationSettings:
    """Claude Code integrations (``claude`` section): action keys whose value
    is read live from Claude Code (see ``claude_integration``), never stored.
    The section itself only holds ``previousStatusline``."""

    statusline: bool = False
    mod: bool = False
    # Stored here, and mirrored into Claude Code's env by
    # ``claude_integration.apply_disable_account_dialog``.
    disable_account_dialog: bool = False


@dataclass(frozen=True)
class RunSettings:
    """Defaults for ``cswap run`` (``run`` section); its flags override them.

    ``share_history``: sessions of every account read and write the one chat
    history in ``~/.claude``, so the account only decides whose quota is
    used. Off gives each account a history of its own.

    ``auto_pick``: a bare ``cswap run`` in an unmapped directory starts on the
    least busy account instead of plain claude on the default login.
    """

    share_history: bool = False
    auto_pick: bool = False
    fail_closed: bool = False
    reserve_percent_5h: float = 0.0
    reserve_percent_7d: float = 0.0


@dataclass(frozen=True)
class UpdateSettings:
    """Update notification (``updates`` section). ``check`` turns the daily
    PyPI lookup behind the "newer version available" hint on or off;
    ``ccswap upgrade`` works either way."""

    check: bool = True


@dataclass(frozen=True)
class TelemetrySettings:
    """Anonymous usage stats (``telemetry`` section). Off until the user opts in;
    see ``ccswap.telemetry`` for what an event holds."""

    enabled: bool = False


@dataclass(frozen=True)
class UsageSettings:
    """Usage collection preferences (``usage`` section).

    ``header_probe``: the usage endpoint never answers a setup-token account
    (``cswap add-token``), so read its 5h/7d utilization from the rate-limit
    headers of a 1-output-token Haiku request instead. Each probe is a real,
    if tiny, request against that account's quota, sent at the normal poll
    cadence, so it is opt-in; off leaves such accounts at "usage unavailable".

    ``fable_probe``: those headers report Fable's weekly limit only on a
    Fable response, so also send a 1-output-token Fable request per poll and
    show its row. A second opt-in because it spends Fable quota, which
    agreeing to a Haiku token did not cover. It acts only with
    ``header_probe`` on.

    ``request_log``: log one INFO line per usage endpoint request (outcome,
    slot, a token tag, process, request and cf-ray ids) so a 429 can be traced
    to what sent it. Off by default; it adds no request.

    ``reset_grants``: also read each Claude account's banked limit resets.
    The usage endpoint reports them only to Claude Code, so that request names
    the installed Claude Code version as its client. Asked at most every six
    hours per account; opt-in because ccswap otherwise identifies as itself.
    """

    header_probe: bool = False
    # Waste warning: an opt-in notice when a weekly window is about to reset
    # with much of it unused (see autoswitch.AutoSwitchEngine).
    waste_warning: bool = False
    waste_warning_hours: int = 6
    waste_warning_pct: int = 40
    fable_probe: bool = False
    request_log: bool = False
    reset_grants: bool = False


@dataclass(frozen=True)
class HistorySettings:
    """Usage history (``history`` section); see ``ccswap.usage_history``.

    ``enabled``: append a row to ``history/usage-YYYY-MM.jsonl`` whenever a
    usage store takes a new reading. Local only, no extra request.
    ``retention_days``: whole monthly files older than this are deleted on write.
    """

    enabled: bool = True
    retention_days: int = 400


# Event kinds ``notify.events`` selects by default: the ones a person away
# from the terminal would act on. ``poll``, ``sleep`` and ``no-switch`` fire
# every tick and are never sent unless named.
NOTIFY_DEFAULT_EVENTS = "switch,account-quarantined,account-exhausted,all-exhausted,switch-blocked,agy-recovery-required,relogin-required,error,spend-active,spend-increase,codex-credits-spent,codex-credit-override"


@dataclass(frozen=True)
class NotifySettings:
    """Auto-switch event notifications (``notify`` section); see ``notify.py``.

    ``command``: a shell command run for each selected event, with the event
    as JSON on stdin and a title and message in the environment. None (the
    default) sends nothing. ``events``: comma-separated event kinds to send.
    """

    command: str | None = None
    events: str = NOTIFY_DEFAULT_EVENTS
    spend_step_usd: float = 5.0


@dataclass(frozen=True)
class GuardSettings:
    """Loopback extra-usage guard proxy settings (``guard`` section); see ``guard.py``."""

    port: int = 8318
    block_extra_usage: bool = True
    block_threshold: float = 98.0


TITLE_PCT_CHOICES: tuple[str, ...] = ("off", "5h", "7d", "both")


@dataclass(frozen=True)
class MenuBarConfig:
    """Menu bar preferences (``menubar`` section).

    ``style`` picks the shell: the tabbed ``popover`` or the ``classic`` text
    menu. ``title_provider`` is whose numbers the menu bar title shows;
    ``auto`` follows the active account closest to its limit. Older versions
    kept these in ``menubar_settings.json``; :func:`load_menubar_settings`
    imports that file once.
    """

    style: str = "popover"
    background: str = "translucent"  # popover surface: "translucent" (macOS material) or "solid"
    title_provider: str = "claude"
    show_account_name: bool = True
    title_pct: str = "both"
    title_scoped: bool = False
    refresh_interval: int = 60
    auto_switch_enabled: bool = False
    codex_auto_switch_enabled: bool = False


BACKGROUND_CHOICES: tuple[str, ...] = ("translucent", "solid")
BURN_PROVIDERS: tuple[str, ...] = ("claude", "codex", "agy")


@dataclass(frozen=True)
class BurnPeer:
    """One opt-in interchangeable provider/model entry for cross-provider burn routing."""

    id: str
    provider: str
    instance_id: str
    model: str
    options: tuple[tuple[str, str | bool], ...] = ()
    model_window: str | None = None

    def to_json(self) -> dict:
        out: dict = {
            "id": self.id,
            "provider": self.provider,
            "instanceId": self.instance_id,
            "model": self.model,
            "options": [{"id": k, "value": v} for k, v in self.options],
        }
        if self.model_window is not None:
            out["modelWindow"] = self.model_window
        return out


@dataclass(frozen=True)
class BurnSettings:
    """Cross-provider expiring-credit burn routing settings (``burn`` section)."""

    enabled: bool = False
    home_peer: str | None = None
    min_unused_pct: float = 15.0
    min_urgency_gain: float = 10.0
    min_hold_seconds: int = 1800
    manual_override_cooldown_seconds: int = 7200
    t3_sync: bool = False
    t3_settings_path: str | None = None
    peers: tuple[BurnPeer, ...] = ()


_SECTION_DEFAULT_SOURCES = {
    "autoswitch": AutoSwitchSettings,
    "ui": UiSettings,
    "credentials": CredentialSettings,
    "claude": ClaudeIntegrationSettings,
    "run": RunSettings,
    "updates": UpdateSettings,
    "usage": UsageSettings,
    "notify": NotifySettings,
    "guard": GuardSettings,
    "menubar": MenuBarConfig,
    "telemetry": TelemetrySettings,
    "history": HistorySettings,
    "burn": BurnSettings,
}


@dataclass(frozen=True)
class SettingSpec:
    """Metadata for one user-tunable settings.json key.

    Single source of truth for bounds/choices: both the lenient clamp on load
    (`_clamped`) and the strict validation in `cswap config set`
    (`parse_setting_value`) read from here, so the two can't drift.
    """

    section: str  # top-level JSON section ("autoswitch", "ui", "updates", "usage")
    json_key: str  # camelCase key inside the section
    field: str  # snake_case AutoSwitchSettings field
    kind: str  # "float" | "optional_float" | "int" | "bool" | "choice" | "string" | "model_thresholds"
    lo: float | None = None
    hi: float | None = None
    choices: tuple[str, ...] = ()
    help: str = ""

    @property
    def dotted(self) -> str:
        return f"{self.section}.{self.json_key}"

    @property
    def default(self):
        return getattr(_SECTION_DEFAULT_SOURCES[self.section](), self.field)


class _ViewChoices(Sequence):
    """"combined" plus every registered provider id, read at use time.

    The registry imports models -> usage_store -> settings, so it cannot be
    imported here at module level.
    """

    def __getitem__(self, index):
        from ccswap import providers

        return ("combined", *providers.PROVIDERS)[index]

    def __len__(self) -> int:
        return len(self[:])


class _TitleProviderChoices(Sequence):
    """"auto" plus every registered provider id, read at use time (see _ViewChoices)."""

    def __getitem__(self, index):
        from ccswap import providers

        return ("auto", *providers.PROVIDERS)[index]

    def __len__(self) -> int:
        return len(self[:])


# settings.json uses camelCase (matching the repo's other JSON artifacts);
# dataclass fields stay snake_case.
SETTING_SPECS: dict[str, SettingSpec] = {
    spec.dotted: spec
    for spec in (
        SettingSpec(
            "autoswitch", "threshold", "threshold", "float", 40.0, 99.9,
            help="Switch when the binding 5h/7d window reaches this pct",
        ),
        SettingSpec(
            "autoswitch", "weeklyThreshold", "weekly_threshold", "optional_float", 50.0, 99.9,
            help="7d and per-model gate below threshold7d/modelThresholds; unset uses threshold",
        ),
        SettingSpec(
            "autoswitch", "intervalSeconds", "interval_seconds", "float", 15.0, 3600.0,
            help="Poll interval for the ccswap auto loop, in seconds",
        ),
        SettingSpec(
            "autoswitch", "warmupFiveHour", "warmup_five_hour", "bool",
            help="Start idle Claude 5h windows with a minimal Haiku request (uses quota)",
        ),
        SettingSpec(
            "autoswitch", "codexWarmup", "codex_warmup", "bool",
            help="Start idle Codex 5h windows with a minimal request (uses quota)",
        ),
        SettingSpec(
            "autoswitch", "refreshAheadMinutes", "refresh_ahead_minutes",
            "optional_float", 10.0, 240.0,
            help="Refresh the active Claude login this many minutes before it expires; unset is off",
        ),
        SettingSpec(
            "autoswitch", "cooldownSeconds", "cooldown_seconds", "float", 0.0, 86400.0,
            help="Minimum seconds between proactive switches",
        ),
        SettingSpec(
            "autoswitch", "hysteresisPct", "hysteresis_pct", "float", 0.0, 50.0,
            help="A target must beat the active account by this many pct",
        ),
        SettingSpec(
            "autoswitch", "strategy", "strategy", "choice",
            choices=("best", "consume-first"),
            help="How auto-switch picks the target account",
        ),
        SettingSpec(
            "autoswitch", "includeApiKeyAccounts", "include_api_key_accounts", "bool",
            help="Allow rotating onto managed API-key accounts (bill per token)",
        ),
        SettingSpec(
            "autoswitch", "unhealthyTicks", "unhealthy_ticks", "int", 1, 100,
            help="Consecutive failed polls before an account is unhealthy",
        ),
        SettingSpec(
            "autoswitch", "model", "model", "string",
            help="Also switch on these models' weekly limits (e.g. Fable, Fable,Opus, or all)",
        ),
        SettingSpec(
            "autoswitch", "windows", "windows", "choice",
            choices=("both", "5h", "7d"),
            help="Which account-wide window(s) bind the switch decision",
        ),
        SettingSpec(
            "autoswitch", "threshold5h", "threshold_5h", "optional_float", 1.0, 99.9,
            help="5h gate; unset uses autoswitch.threshold. Any gate trips a switch",
        ),
        SettingSpec(
            "autoswitch", "threshold7d", "threshold_7d", "optional_float", 1.0, 99.9,
            help="Claude 7d and Codex Weekly gate; unset uses autoswitch.threshold",
        ),
        SettingSpec(
            "autoswitch", "codexThreshold", "codex_threshold", "optional_float", 1.0, 99.9,
            help="Codex Weekly gate on its own; unset uses autoswitch.threshold7d",
        ),
        SettingSpec(
            "autoswitch", "modelThresholds", "model_thresholds", "model_thresholds",
            help="Per-model gates, e.g. Fable=40 or Fable=40,Opus=70 (each 1-99.9)",
        ),
        SettingSpec(
            "autoswitch", "weeklyCaps", "weekly_caps", "model_thresholds",
            help="Treat an account as full at part of its weekly limit, e.g. 3=60 (slot=pct)",
        ),
        SettingSpec(
            "autoswitch", "antigravity", "antigravity", "bool",
            help="Also switch the shared Antigravity login from ccswap auto (Gemini quota)",
        ),
        SettingSpec(
            "autoswitch", "codex", "codex_auto", "bool",
            help="Also run Codex auto-switching and credit-spend alerts from ccswap auto",
        ),
        SettingSpec(
            "autoswitch", "antigravityWarmup", "antigravity_warmup", "bool",
            help="Start idle Antigravity Gemini 5h windows with a one-line prompt (uses quota)",
        ),
        SettingSpec(
            "autoswitch", "homeAccount", "home_account", "string",
            help="Account to return to once it recovers (email; 'config set' accepts a number or email)",
        ),
        SettingSpec(
            "autoswitch", "creditFallback", "credit_fallback", "string",
            help="Account with extra-usage credits to use once every account is spent (number or email)",
        ),
        SettingSpec(
            "autoswitch", "creditFallbackAllowUnlimited", "credit_fallback_allow_unlimited", "bool",
            help="Allow creditFallback to park on an account with unlimited (uncapped) extra-usage spend",
        ),
        SettingSpec(
            "ui", "theme", "theme", "choice", choices=("dark", "light", "auto"),
            help="Color theme; auto follows the terminal background",
        ),
        SettingSpec(
            "ui", "quotaDisplay", "quota_display", "choice", choices=tuple(QuotaDirection),
            help="Show the percentage of quota used or remaining",
        ),
        SettingSpec(
            "ui", "quotaLabels", "quota_labels", "choice", choices=tuple(QuotaLabels),
            help="Words to show after quota percentages: used, left, both, or none",
        ),
        SettingSpec(
            "ui", "usageBars", "usage_bars", "bool",
            help="Draw a coloured usage bar per window in list/status on a colour terminal",
        ),
        SettingSpec(
            "ui", "orgTag", "org_tag", "choice", choices=("auto", "on", "off"),
            help="Show the [org] tag beside accounts; auto only where accounts share an email",
        ),
        SettingSpec(
            "ui", "view", "view", "choice",
            choices=_ViewChoices(),
            help="Dashboard view: all providers, or only one",
        ),
        SettingSpec(
            "ui", "mask", "mask", "bool",
            help="Mask account emails and organization names in the TUI, Claude Code mod and statusline",
        ),
        SettingSpec(
            "ui", "starPrompt", "star_prompt", "bool",
            help="Ask for a GitHub star after a switch off a nearly exhausted account",
        ),
        SettingSpec(
            "credentials", "backend", "backend", "choice",
            choices=("auto", "file"),
            help=(
                "macOS: file never touches the Keychain (for headless/SSH-only "
                "machines); auto detects it. A running `ccswap guard` reads it "
                "once at start, so restart the guard after a change"
            ),
        ),
        SettingSpec(
            "claude", "statusline", "statusline", "bool",
            help="ccswap statusline in Claude Code (off restores yours)",
        ),
        SettingSpec(
            "claude", "mod", "mod", "bool",
            help="ccswap mod (Claude Code plugin ccswap@ccswap)",
        ),
        SettingSpec(
            "run", "shareHistory", "share_history", "bool",
            help="ccswap run shares chat history unless --no-share-history",
        ),
        SettingSpec(
            "run", "autoPick", "auto_pick", "bool",
            help="A bare ccswap run in an unmapped directory picks the account with the fewest live sessions and room left",
        ),
        SettingSpec(
            "run", "failClosed", "fail_closed", "bool",
            help="Exit 3 instead of launching the exhausted default login when ccswap run auto-pick finds no account with room",
        ),
        SettingSpec(
            "run", "reservePercent5h", "reserve_percent_5h", "float", 0.0, 50.0,
            help="Percentage headroom reserved per live session on 5h-bound windows during ccswap run auto-pick",
        ),
        SettingSpec(
            "run", "reservePercent7d", "reserve_percent_7d", "float", 0.0, 50.0,
            help="Percentage headroom reserved per live session on 7d-bound windows during ccswap run auto-pick",
        ),
        SettingSpec(
            "notify", "command", "command", "string",
            help="Shell command run on auto-switch events (event JSON on stdin; CCSWAP_TITLE, CCSWAP_MESSAGE in env)",
        ),
        SettingSpec(
            "notify", "events", "events", "string",
            help="Comma-separated auto-switch event kinds that run notify.command",
        ),
        SettingSpec(
            "notify", "spendStepUsd", "spend_step_usd", "float", 0.01, 10000.0,
            help="Spend increase per account, in the account's billing currency, that triggers a spend-increase notification",
        ),
        SettingSpec(
            "guard", "port", "port", "int", 1024, 65535,
            help="Loopback port for `ccswap guard serve` (ANTHROPIC_BASE_URL proxy)",
        ),
        SettingSpec(
            "guard", "blockExtraUsage", "block_extra_usage", "bool",
            help="Block POST /v1/messages locally with HTTP 429 once paid extra usage or threshold is reached",
        ),
        SettingSpec(
            "guard", "blockThreshold", "block_threshold", "float", 50.0, 100.0,
            help="Utilization percentage at which `ccswap guard` trips and blocks further message requests",
        ),
        SettingSpec(
            "updates", "check", "check", "bool",
            help="Check PyPI once a day and print a hint when a newer release exists",
        ),
        SettingSpec(
            "telemetry", "enabled", "enabled", "bool",
            help="Send anonymous usage stats (command name, version, OS); never emails, tokens or paths",
        ),
        SettingSpec(
            "history", "enabled", "enabled", "bool",
            help="Record each new usage reading to history/usage-YYYY-MM.jsonl for ccswap history",
        ),
        SettingSpec(
            "history", "retentionDays", "retention_days", "int", 1, 3650,
            help="Delete monthly usage history files older than this many days",
        ),
        SettingSpec(
            "usage", "headerProbe", "header_probe", "bool",
            help="Read setup-token usage from a 1-token Haiku request's rate-limit headers (opt-in: uses quota)",
        ),
        SettingSpec(
            "usage", "fableProbe", "fable_probe", "bool",
            help="With usage.headerProbe, also read Fable's weekly limit from a 1-token Fable request (opt-in: uses Fable quota)",
        ),
        SettingSpec(
            "usage", "requestLog", "request_log", "bool",
            help="Log one line per usage request (slot, token tag, request id, cf-ray) to trace a 429 (opt-in)",
        ),
        SettingSpec(
            "usage", "resetGrants", "reset_grants", "bool",
            help="Show Claude banked resets, read every 6 hours as the installed Claude Code (opt-in)",
        ),
        SettingSpec(
            "usage", "wasteWarning", "waste_warning", "bool",
            help="Warn shortly before a weekly window resets with much of it unused",
        ),
        SettingSpec(
            "usage", "wasteWarningHours", "waste_warning_hours", "int", 1, 168,
            help="Warn when the weekly window resets within this many hours",
        ),
        SettingSpec(
            "usage", "wasteWarningPct", "waste_warning_pct", "int", 1, 100,
            help="Warn only when at least this pct of the weekly window is unused",
        ),
        SettingSpec(
            "menubar", "style", "style", "choice", choices=("popover", "classic"),
            help="Menu bar shell: tabbed popover or the classic text menu",
        ),
        SettingSpec(
            "menubar", "background", "background", "choice", choices=BACKGROUND_CHOICES,
            help="Popover background: translucent macOS material or solid graphite",
        ),
        SettingSpec(
            "menubar", "titleProvider", "title_provider", "choice",
            choices=_TitleProviderChoices(),
            help="Whose usage the menu bar title shows; auto picks the account closest to its limit",
        ),
        SettingSpec(
            "menubar", "showAccountName", "show_account_name", "bool",
            help="Show the active account's name in the menu bar title",
        ),
        SettingSpec(
            "menubar", "titlePct", "title_pct", "choice", choices=TITLE_PCT_CHOICES,
            help="Which usage percentages the menu bar title shows",
        ),
        SettingSpec(
            "menubar", "titleScoped", "title_scoped", "bool",
            help="Also show per-model limits (e.g. Fable) in the menu bar title",
        ),
        SettingSpec(
            "claude", "disableAccountDialog", "disable_account_dialog", "bool",
            help="Open Claude Code sessions continue after a switch without asking (sets CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG in Claude Code's settings.json)",
        ),
        SettingSpec(
            "menubar", "refreshInterval", "refresh_interval", "int", 15, 3600,
            help="Seconds between menu bar usage refreshes",
        ),
        SettingSpec(
            "menubar", "autoSwitch", "auto_switch_enabled", "bool",
            help="Run Claude Code auto-switching inside the menu bar app",
        ),
        SettingSpec(
            "menubar", "codexAutoSwitch", "codex_auto_switch_enabled", "bool",
            help="Run Codex auto-switching inside the menu bar app",
        ),
        SettingSpec(
            "burn", "enabled", "enabled", "bool",
            help="Enable cross-provider expiring-credit burn routing across opt-in peers",
        ),
        SettingSpec(
            "burn", "homePeer", "home_peer", "string",
            help="Preferred peer id to return to when no eligible peer has urgent remaining weekly quota",
        ),
        SettingSpec(
            "burn", "minUnusedPct", "min_unused_pct", "float", 5.0, 95.0,
            help="Minimum remaining weekly percentage to treat a peer as urgent for earliest-reset burn routing",
        ),
        SettingSpec(
            "burn", "minUrgencyGain", "min_urgency_gain", "float", 0.0, 100.0,
            help="Minimum daily burn-rate lead (%/day) required to switch between urgent peers resetting within 1h",
        ),
        SettingSpec(
            "burn", "minHoldSeconds", "min_hold_seconds", "int", 0, 86400,
            help="Minimum seconds to hold an active usable burn peer before switching again",
        ),
        SettingSpec(
            "burn", "manualOverrideCooldownSeconds", "manual_override_cooldown_seconds", "int", 0, 604800,
            help="Seconds to pause T3 Code sync after detecting a manual defaultModelSelection edit",
        ),
        SettingSpec(
            "burn", "t3Sync", "t3_sync", "bool",
            help="Automatically sync T3 Code's defaultModelSelection and fallbackModelSelection",
        ),
        SettingSpec(
            "burn", "t3SettingsPath", "t3_settings_path", "string",
            help="Path to T3 Code settings.json (default: ~/.t3/userdata/settings.json)",
        ),
    )
}

# Setting these runs an install/uninstall instead of writing settings.json;
# their value is whatever Claude Code currently has.
ACTION_KEYS = frozenset({"claude.statusline", "claude.mod"})
DISABLE_ACCOUNT_DIALOG_KEY = "claude.disableAccountDialog"

_AUTOSWITCH_KEYS: dict[str, str] = {
    spec.field: spec.json_key
    for spec in SETTING_SPECS.values()
    if spec.section == "autoswitch"
}

# Every key the loaders read, per section. Anything else in the file is read
# by nothing.
_SECTION_KEYS: dict[str, tuple[str, ...]] = {
    section: tuple(
        spec.json_key for spec in SETTING_SPECS.values() if spec.section == section
    ) + (("peers",) if section == "burn" else ())
    for section in _SECTION_DEFAULT_SOURCES
}

# How alike two names must be (difflib ratio, compared without case) before
# one is offered as the spelling the other meant. 0.9 admits one wrong,
# missing or extra character in all but the shortest names, and another word
# separator ("weekly_threshold"). A name that only shares a word with a real
# key ("maxThreshold", "holdSeconds") scores below it.
_TYPO_CUTOFF = 0.9

# A shortened name scores too low for that and is matched as a prefix:
# "interval" and "cooldown", which are `cswap auto` flag names, for
# intervalSeconds and cooldownSeconds. Shorter than this is not a name.
_PREFIX_MIN_LENGTH = 3


@dataclass(frozen=True)
class UnrecognizedKey:
    """A key in settings.json that nothing reads, so it changes nothing.

    ``dotted`` is ``section.key`` for a key inside a known section and the
    bare name for a top-level key that is not a section. ``suggestion`` is
    the valid name it most resembles, when one is close enough to be a typo.
    The two are equal for a setting written flat at the top level
    (``"autoswitch.threshold": 80``): the right name in the wrong place.
    """

    dotted: str
    suggestion: str | None = None

    def describe(self) -> str:
        # The key is the file's own text, so it is quoted: a stray space or a
        # newline in it stays visible and on one line.
        if self.suggestion is None:
            hint = ""
        elif self.suggestion == self.dotted:
            section, _, key = self.dotted.partition(".")
            hint = f"; it belongs inside {section!r} as {key!r}"
        else:
            hint = f"; did you mean {self.suggestion}?"
        return (
            f"{self.dotted!r} is not a key this version reads, "
            f"so it has no effect{hint}"
        )


def settings_lock(backup_root: Path) -> FileLock:
    """Held around every read-modify-write of settings.json, so two writers
    (the CLI, the TUI, the menu bar) can't drop each other's change. Not
    reentrant: take it once per write."""
    return FileLock(Path(backup_root) / ".settings.lock")


def settings_path(backup_root: Path) -> Path:
    return backup_root / SETTINGS_FILENAME


def settings_stamp(backup_root: Path) -> tuple[float | None, float | None]:
    """Change token for the effective settings: both files' mtimes."""
    stamp = []
    for path in (settings_path(backup_root), backup_root / LOCAL_SETTINGS_FILENAME):
        try:
            stamp.append(path.stat().st_mtime)
        except OSError:
            stamp.append(None)
    return tuple(stamp)


def settings_write_path(backup_root: Path) -> Path:
    """The file a settings write lands in: ``settings.local.json`` once someone
    has created it, else ``settings.json``. ``lexists``: a dangling link counts,
    as it does for ``atomic_write_json``."""
    local = backup_root / LOCAL_SETTINGS_FILENAME
    return local if os.path.lexists(local) else settings_path(backup_root)


def _overlay(base: dict, local: dict) -> dict:
    """``base`` with ``local`` laid over it, one level under each section."""
    out = dict(base)
    for key, value in local.items():
        old = out.get(key)
        out[key] = {**old, **value} if isinstance(value, dict) and isinstance(old, dict) else value
    return out


def parse_model_names(value: str | None) -> tuple[str, ...]:
    """Split a comma-separated model list, trimmed and case-insensitively
    deduped (first spelling wins). Shared by the auto engine and the manual
    switch strategies so both read ``autoswitch.model`` identically."""
    if not value:
        return ()
    seen: dict[str, str] = {}
    for part in value.split(","):
        name = part.strip()
        if name and name.lower() not in seen:
            seen[name.lower()] = name
    return tuple(seen.values())


def parse_window_selection(value: str | None) -> tuple[str, ...]:
    """``autoswitch.windows`` ("both"/"5h"/"7d") as the tuple ``oauth.
    relevant_windows``'s ``account_windows`` filter expects. An unrecognized
    value (a hand-edited settings.json, an older/newer schema) degrades to
    "both" rather than silently binding on neither window."""
    if value == "5h":
        return ("5h",)
    if value == "7d":
        return ("7d",)
    return ("5h", "7d")


def _pct_bounds() -> tuple[float, float]:
    """Per-gate percentage bounds. Wider than ``autoswitch.threshold``
    (floor 40) so a precious window such as Fable can trip earlier."""
    spec = SETTING_SPECS["autoswitch.threshold5h"]
    return float(spec.lo), float(spec.hi)


def _format_pct(pct: float) -> str:
    return str(int(pct)) if float(pct).is_integer() else str(pct)


def _is_slot_name(name: str) -> bool:
    # ASCII only: "²".isdigit() is True, but int("²") raises.
    return name.isascii() and name.isdigit()


def weekly_cap_map(value: str | None) -> dict[str, float]:
    """``autoswitch.weeklyCaps`` as slot -> cap pct (non-slot names dropped)."""
    # "03" names slot 3: slots are stored and looked up without leading zeros.
    return {str(int(name)): pct for name, pct in parse_model_thresholds(value) if _is_slot_name(name)}


def parse_model_thresholds(value: str | None) -> tuple[tuple[str, float], ...]:
    """Lenient ``"Fable=40, Opus=70"`` parse for load time.

    Blank, malformed, and out-of-range pairs are dropped. Names are
    case-insensitively deduped (first spelling wins). ``None`` and
    non-strings yield nothing, so a garbage settings.json value disables
    the extra gates instead of crashing ``ccswap auto``.
    """
    if not isinstance(value, str) or not value.strip():
        return ()
    lo, hi = _pct_bounds()
    seen: dict[str, tuple[str, float]] = {}
    for part in value.split(","):
        if "=" not in part:
            continue
        name, raw = part.split("=", 1)
        name = name.strip()
        if not name:
            continue
        try:
            pct = float(raw.strip())
        except ValueError:
            continue
        if not lo <= pct <= hi:
            continue
        key = name.lower()
        if key not in seen:
            seen[key] = (name, pct)
    return tuple(seen.values())


def format_model_thresholds(pairs: tuple[tuple[str, float], ...]) -> str:
    return ",".join(f"{name}={_format_pct(pct)}" for name, pct in pairs)


def with_model_threshold(
    value: str | None, name: str, pct: float | None
) -> str | None:
    """``modelThresholds`` with one model's gate set, or removed when
    ``pct`` is None. Other models stay, in their original order. None when
    nothing remains."""
    kept = [
        (model, threshold)
        for model, threshold in parse_model_thresholds(value)
        if model.lower() != name.lower()
    ]
    if pct is not None:
        kept.append((name, float(pct)))
    if not kept:
        return None
    return format_model_thresholds(tuple(kept))


def parse_model_thresholds_strict(
    raw_value: str, dotted: str = "autoswitch.modelThresholds", example: str = "Fable=40"
) -> str:
    """CLI parse: every pair must be ``Name=PCT`` inside the threshold band.

    Returns the canonical ``Fable=40,Opus=70`` spelling. ``dotted`` and
    ``example`` name the key in errors (``autoswitch.weeklyCaps`` uses it too).
    """
    value = raw_value.strip()
    if not value:
        raise ConfigError(
            f"{dotted} expects Name=PCT pairs (e.g. {example}); "
            f"use 'ccswap config unset {dotted}' to clear it"
        )
    lo, hi = _pct_bounds()
    parsed: list[tuple[str, float]] = []
    seen: set[str] = set()
    for part in value.split(","):
        piece = part.strip()
        if not piece:
            continue
        if "=" not in piece:
            raise ConfigError(
                f"{dotted} expects Name=PCT pairs "
                f"(e.g. {example}), got '{piece}'"
            )
        name, raw = piece.split("=", 1)
        name = name.strip()
        if not name:
            raise ConfigError(
                f"{dotted} expects Name=PCT pairs "
                f"(e.g. {example}), got '{piece}'"
            )
        try:
            pct = float(raw.strip())
        except ValueError:
            raise ConfigError(
                f"{dotted} expects a number after '=', "
                f"got '{piece}'"
            ) from None
        if not lo <= pct <= hi:
            raise ConfigError(
                f"{dotted} percentages must be between "
                f"{format_setting_value(lo)} and {format_setting_value(hi)}, "
                f"got '{piece}'"
            )
        key = name.lower()
        if key in seen:
            continue
        seen.add(key)
        parsed.append((name, pct))
    if not parsed:
        raise ConfigError(
            f"{dotted} expects Name=PCT pairs (e.g. {example})"
        )
    return format_model_thresholds(tuple(parsed))


def effective_model_names(settings: AutoSwitchSettings) -> tuple[str, ...]:
    """Models whose weekly window binds a decision.

    The union of ``autoswitch.model`` and every name in
    ``autoswitch.modelThresholds``, so ``Fable=40`` alone is enough to watch
    Fable — the shared ``model`` list is not a second switch that has to be
    set in lockstep.
    """
    names = list(parse_model_names(settings.model))
    seen = {name.lower() for name in names}
    for name, _pct in parse_model_thresholds(settings.model_thresholds):
        if name.lower() not in seen:
            names.append(name)
            seen.add(name.lower())
    return tuple(names)


@dataclass(frozen=True)
class GateThresholds:
    """Per-window switch thresholds. Missing labels inherit ``default``.

    ``overrides`` is keyed by lowercased label (``"5h"``, ``"7d"``, or a
    model display name). Entries equal to ``default`` are omitted, so "no
    overrides" means every gate shares one number and the engine's existing
    headroom math applies unchanged.
    """

    default: float
    overrides: dict[str, float]

    def for_label(self, label: str) -> float:
        return self.overrides.get(label.lower(), self.default)


def gate_thresholds(settings: AutoSwitchSettings) -> GateThresholds:
    """Effective per-gate thresholds for one settings snapshot.

    Each window takes the first one set: 5h ``threshold_5h``; 7d
    ``threshold_7d``, ``weekly_threshold``; a model window
    ``model_thresholds[M]``, ``weekly_threshold``; then ``threshold``.
    """
    default = float(settings.threshold)
    weekly = settings.weekly_threshold
    overrides: dict[str, float] = {}
    if weekly is not None:
        # Upstream's weeklyThreshold, as an alias under the specific keys.
        for label in ("7d", *parse_model_names(settings.model)):
            overrides[label.lower()] = float(weekly)
    if settings.threshold_5h is not None:
        overrides["5h"] = float(settings.threshold_5h)
    if settings.threshold_7d is not None:
        overrides["7d"] = float(settings.threshold_7d)
    for name, pct in parse_model_thresholds(settings.model_thresholds):
        overrides[name.lower()] = float(pct)
    overrides = {key: pct for key, pct in overrides.items() if pct != default}
    return GateThresholds(default, overrides)


def _clamped(settings: AutoSwitchSettings) -> AutoSwitchSettings:
    """Clamp values into the SETTING_SPECS ranges; bad types → the default."""

    def num(value, default: float | None, lo: float, hi: float) -> float | None:
        # json.loads accepts NaN/Infinity literals and min/max pass NaN
        # through unclamped, so a non-finite float is garbage too (a NaN line
        # would silently never be crossed). Floats only: an int is always
        # finite, and isfinite() would overflow on one too large for a float
        # — the clamp below handles that without ever converting it.
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or (isinstance(value, float) and not math.isfinite(value))
        ):
            return default
        return float(min(max(value, lo), hi))

    kwargs = {}
    for spec in SETTING_SPECS.values():
        if spec.section != "autoswitch":
            continue
        value = getattr(settings, spec.field)
        if spec.kind in ("float", "int"):
            clamped = num(value, spec.default, spec.lo, spec.hi)
            kwargs[spec.field] = int(clamped) if spec.kind == "int" else clamped
        elif spec.kind == "bool":
            if isinstance(value, str):
                # Never bool(str): bool("false") is True, so a hand-edited
                # quoted "false" would switch the flag on rather than off. A
                # quoted boolean is read by the same words `cswap config set`
                # accepts; anything else is a bad type and reverts to the
                # default like the other kinds do.
                parsed = _BOOL_WORDS.get(value.strip().lower())
                if parsed is None:
                    _logger.warning(
                        "settings.json: %s expects a boolean, got %r; using %r",
                        spec.dotted, value, spec.default,
                    )
                    parsed = spec.default
                kwargs[spec.field] = parsed
            else:
                kwargs[spec.field] = (
                    value is True
                    if spec.field in (
                        "warmup_five_hour",
                        "codex_warmup",
                        "antigravity",
                        "codex_auto",
                        "antigravity_warmup",
                        "credit_fallback_allow_unlimited",
                    )
                    else bool(value)
                )
        elif spec.kind == "string":
            # A non-empty string keeps as-is; anything else reverts to default
            # (None) so a null/garbage settings.json value disables the filter.
            kwargs[spec.field] = value if isinstance(value, str) and value else spec.default
        elif spec.kind == "optional_float":
            # None inherits autoswitch.threshold. A bad type does too, rather
            # than crashing; an out-of-range number clamps like the other pcts.
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or (isinstance(value, float) and not math.isfinite(value))
                # A hand-written 0 means off, not the 10-minute minimum.
                or (spec.field == "refresh_ahead_minutes" and value <= 0)
            ):
                kwargs[spec.field] = None
            else:
                kwargs[spec.field] = float(min(max(value, spec.lo), spec.hi))
        elif spec.kind == "model_thresholds":
            pairs = parse_model_thresholds(value if isinstance(value, str) else None)
            kwargs[spec.field] = format_model_thresholds(pairs) if pairs else None
        else:  # choice
            if value not in spec.choices:
                _logger.warning(
                    "settings.json: unsupported %s %r; using %r",
                    spec.dotted, value, spec.default,
                )
                value = spec.default
            kwargs[spec.field] = value
    return AutoSwitchSettings(**kwargs)


def _read_raw(path: Path) -> dict:
    """``settings.json`` with the ``settings.local.json`` beside it laid over it."""
    return _overlay(_read_file(path), _read_file(path.with_name(LOCAL_SETTINGS_FILENAME)))


def _split_quota_preferences(raw: dict) -> dict:
    # Earlier fork builds stored "both"/"none" in the direction field.
    ui = raw.get("ui")
    if isinstance(ui, dict) and ui.get("quotaDisplay") in ("both", "none"):
        ui.setdefault("quotaLabels", ui.pop("quotaDisplay"))
    return raw


def _read_file(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text(encoding="utf-8").strip() or "{}")
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as e:
        _logger.warning("Could not read %s (%s); using defaults", path, e)
        return {}
    if not isinstance(raw, dict):
        _logger.warning("%s is not a JSON object; using defaults", path)
        return {}
    return _split_quota_preferences(raw)


def _nearest(name: str, valid: tuple[str, ...]) -> str | None:
    """The valid name ``name`` most resembles, or None when none is close:
    the only one it is a prefix of, else the nearest spelling."""
    by_lower = {v.lower(): v for v in valid}
    lowered = name.lower()
    if len(lowered) >= _PREFIX_MIN_LENGTH:
        longer = [v for low, v in by_lower.items() if low.startswith(lowered)]
        if len(longer) == 1:
            return longer[0]
    close = difflib.get_close_matches(lowered, by_lower, n=1, cutoff=_TYPO_CUTOFF)
    return by_lower[close[0]] if close else None


def _unrecognized(raw: dict) -> list[UnrecognizedKey]:
    """Keys in a parsed settings file that no loader reads, in file order."""
    found = []
    for name, value in raw.items():
        if name == "schemaVersion":
            continue
        known = _SECTION_KEYS.get(name)
        if known is None:
            # A dotted setting name here is the spelling `cswap config`
            # prints, written as one flat key.
            flat = name if name in SETTING_SPECS else None
            found.append(
                UnrecognizedKey(name, flat or _nearest(name, tuple(_SECTION_KEYS)))
            )
        elif isinstance(value, dict):
            for key in value:
                if key not in known:
                    near = _nearest(key, known)
                    found.append(
                        UnrecognizedKey(
                            f"{name}.{key}", f"{name}.{near}" if near else None
                        )
                    )
    return found


def unrecognized_keys(backup_root: Path) -> list[UnrecognizedKey]:
    """Keys in settings.json that nothing reads: a typo'd or misplaced key,
    or one written by another version. They survive every write; they just
    do nothing, which the file alone does not show."""
    return _unrecognized(_read_raw(settings_path(backup_root)))


def log_unrecognized_keys(backup_root: Path) -> None:
    """Log one warning per key ``unrecognized_keys`` finds.

    For a process that keeps running to call once as it starts, not for the
    loaders: they run on every command, so a key left in the file would add
    a line to the log each time, and the first of them runs before the log
    file is attached, where a warning lands on stderr instead.
    """
    for item in unrecognized_keys(backup_root):
        _logger.warning("settings.json: %s", item.describe())


def load_settings(backup_root: Path) -> AutoSwitchSettings:
    """Load the autoswitch section; missing/corrupt file or fields → defaults."""
    raw = _read_raw(settings_path(backup_root))
    section = raw.get("autoswitch")
    if not isinstance(section, dict):
        return AutoSwitchSettings()
    kwargs = {}
    for field, json_key in _AUTOSWITCH_KEYS.items():
        if json_key in section:
            kwargs[field] = section[json_key]
    try:
        settings = AutoSwitchSettings(**kwargs)
    except TypeError:
        settings = AutoSwitchSettings()
    return _clamped(settings)


def load_ui_settings(backup_root: Path) -> UiSettings:
    """Load the ui section; missing/corrupt file or a bad value → its default."""
    raw = _read_raw(settings_path(backup_root))
    section = raw.get("ui")
    default = UiSettings()
    if not isinstance(section, dict):
        return default
    theme = section.get("theme", default.theme)
    if theme not in SETTING_SPECS["ui.theme"].choices:
        _logger.warning(
            "settings.json: unsupported ui.theme %r; using %r",
            theme, default.theme,
        )
        theme = default.theme
    view = section.get("view", default.view)
    if view not in SETTING_SPECS["ui.view"].choices:
        _logger.warning(
            "settings.json: unsupported ui.view %r; using %r",
            view, default.view,
        )
        view = default.view
    mask = section.get("mask", default.mask)
    if not isinstance(mask, bool):
        _logger.warning(
            "settings.json: unsupported ui.mask %r; using %r",
            mask, default.mask,
        )
        mask = default.mask
    star_prompt = section.get("starPrompt", default.star_prompt)
    if not isinstance(star_prompt, bool):
        _logger.warning(
            "settings.json: ui.starPrompt %r is not true or false; using %r",
            star_prompt, default.star_prompt,
        )
        star_prompt = default.star_prompt
    usage_bars = section.get("usageBars", default.usage_bars)
    if not isinstance(usage_bars, bool):
        _logger.warning(
            "settings.json: ui.usageBars %r is not true or false; using %r",
            usage_bars, default.usage_bars,
        )
        usage_bars = default.usage_bars
    org_tag = section.get("orgTag", default.org_tag)
    if org_tag not in SETTING_SPECS["ui.orgTag"].choices:
        _logger.warning(
            "settings.json: unsupported ui.orgTag %r; using %r",
            org_tag, default.org_tag,
        )
        org_tag = default.org_tag
    quota_display = section.get("quotaDisplay", default.quota_display)
    if quota_display not in SETTING_SPECS["ui.quotaDisplay"].choices:
        _logger.warning("settings.json: unsupported ui.quotaDisplay %r; using used", quota_display)
        quota_display = default.quota_display
    quota_labels = section.get("quotaLabels", default.quota_labels)
    if quota_labels not in SETTING_SPECS["ui.quotaLabels"].choices:
        _logger.warning("settings.json: unsupported ui.quotaLabels %r; using left", quota_labels)
        quota_labels = default.quota_labels
    return UiSettings(
        theme=theme, view=view, mask=mask, star_prompt=star_prompt,
        org_tag=org_tag, usage_bars=usage_bars, quota_display=QuotaDirection(quota_display), quota_labels=QuotaLabels(quota_labels),
    )


LEGACY_MENUBAR_FILE = "menubar_settings.json"


def _menubar_from_section(section: dict) -> MenuBarConfig:
    default = MenuBarConfig()
    values = {}
    for spec in SETTING_SPECS.values():
        if spec.section != "menubar" or spec.json_key not in section:
            continue
        value = section[spec.json_key]
        ok = (
            value in spec.choices if spec.kind == "choice"
            else isinstance(value, bool) if spec.kind == "bool"
            else isinstance(value, int) and not isinstance(value, bool) and spec.lo <= value <= spec.hi
        )
        if ok:
            values[spec.field] = value
        else:
            _logger.warning(
                "settings.json: unsupported %s %r; using %r",
                spec.dotted, value, getattr(default, spec.field),
            )
    return replace(default, **values)


def _import_legacy_menubar(backup_root: Path) -> MenuBarConfig | None:
    """One-time import of ``menubar_settings.json`` (snake_case keys) into settings.json.

    The old file is left in place, so going back to an older ccswap keeps its
    settings. Returns None when there is nothing to import.
    """
    legacy = backup_root / LEGACY_MENUBAR_FILE
    try:
        old = json.loads(legacy.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(old, dict):
        return None
    by_field = {s.field: s.json_key for s in SETTING_SPECS.values() if s.section == "menubar"}
    config = _menubar_from_section({by_field[k]: v for k, v in old.items() if k in by_field})
    try:
        save_menubar_settings(backup_root, config)
    except (ConfigError, OSError) as e:
        _logger.warning("Could not import %s into settings.json: %s", legacy, e)
    return config


def _unreadable(path: Path) -> bool:
    """The file exists but is not a JSON object (``_read_raw`` returns {} for both that and a real ``{}``)."""
    try:
        return not isinstance(json.loads(path.read_text(encoding="utf-8")), dict)
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True


def load_menubar_settings(backup_root: Path) -> MenuBarConfig:
    """Load the menubar section; a bad value falls back to its default.

    With no menubar section yet, settings from an older ccswap's
    ``menubar_settings.json`` are imported once.
    """
    path = settings_path(backup_root)
    raw = _read_raw(path)
    section = raw.get("menubar")
    if isinstance(section, dict):
        return _menubar_from_section(section)
    if not raw and _unreadable(path):
        # Unreadable settings.json: defaults, like every other section. The old
        # file may predate changes made since, so it is not a safe stand-in.
        return MenuBarConfig()
    return _import_legacy_menubar(backup_root) or MenuBarConfig()


def save_menubar_settings(backup_root: Path, config: MenuBarConfig) -> None:
    """Write the menubar section, keeping only values that differ from the defaults.

    Defaults stay out of the file so a later default change reaches everyone
    (the reason ``set_setting`` writes one key at a time).
    """
    path = settings_write_path(backup_root)
    default = MenuBarConfig()
    with settings_lock(backup_root):
        raw = _read_raw_for_write(path)
        raw["schemaVersion"] = raw.get("schemaVersion", SETTINGS_SCHEMA_VERSION)
        raw["menubar"] = {
            spec.json_key: getattr(config, spec.field)
            for spec in SETTING_SPECS.values()
            if spec.section == "menubar" and getattr(config, spec.field) != getattr(default, spec.field)
        }
        atomic_write_json(path, raw)


def load_credential_settings(backup_root: Path) -> CredentialSettings:
    """Load the credentials section; missing/corrupt/bad fields → defaults."""
    raw = _read_raw(settings_path(backup_root))
    section = raw.get("credentials")
    default = CredentialSettings()
    if not isinstance(section, dict):
        return default
    backend = section.get("backend", default.backend)
    if (
        not isinstance(backend, str)
        or backend not in SETTING_SPECS["credentials.backend"].choices
    ):
        _logger.warning(
            "settings.json: unsupported credentials.backend %r; using %r",
            backend, default.backend,
        )
        backend = default.backend
    return CredentialSettings(backend=backend)


def load_claude_settings(backup_root: Path) -> ClaudeIntegrationSettings:
    """Load the stored part of the claude section; a non-bool value → default."""
    section = _read_raw(settings_path(backup_root)).get("claude")
    value = section.get("disableAccountDialog") if isinstance(section, dict) else None
    return ClaudeIntegrationSettings(
        disable_account_dialog=value if isinstance(value, bool) else False
    )


def load_run_settings(backup_root: Path) -> RunSettings:
    """Load the run section; missing/corrupt file or non-bool value → default."""
    chosen = explicit_share_history(backup_root)
    section = _read_raw(settings_path(backup_root)).get("run")
    default = RunSettings()
    pick = section.get("autoPick") if isinstance(section, dict) else None
    fail_closed = section.get("failClosed") if isinstance(section, dict) else None
    res_5h = section.get("reservePercent5h") if isinstance(section, dict) else None
    res_7d = section.get("reservePercent7d") if isinstance(section, dict) else None
    return RunSettings(
        share_history=default.share_history if chosen is None else chosen,
        auto_pick=pick if isinstance(pick, bool) else default.auto_pick,
        fail_closed=fail_closed if isinstance(fail_closed, bool) else default.fail_closed,
        reserve_percent_5h=(
            float(res_5h)
            if isinstance(res_5h, (int, float)) and not isinstance(res_5h, bool) and 0.0 <= float(res_5h) <= 50.0
            else default.reserve_percent_5h
        ),
        reserve_percent_7d=(
            float(res_7d)
            if isinstance(res_7d, (int, float)) and not isinstance(res_7d, bool) and 0.0 <= float(res_7d) <= 50.0
            else default.reserve_percent_7d
        ),
    )


def explicit_share_history(backup_root: Path) -> bool | None:
    """``run.shareHistory`` as the user set it; None when they never did.

    ``load_run_settings`` answers "what applies"; this answers "who decided".
    The two differ where it matters: a default that cannot be honored (history
    sharing on Windows) is dropped silently while a setting someone wrote
    earns a warning, and only a user who never chose is told that sharing is
    the default. A value that is not a boolean counts as never set.
    """
    section = _read_raw(settings_path(backup_root)).get("run")
    value = section.get("shareHistory") if isinstance(section, dict) else None
    return value if isinstance(value, bool) else None


def load_update_settings(backup_root: Path) -> UpdateSettings:
    """Load the updates section; missing/corrupt file or non-boolean → default."""
    raw = _read_raw(settings_path(backup_root))
    section = raw.get("updates")
    default = UpdateSettings()
    if not isinstance(section, dict):
        return default
    check = section.get("check", default.check)
    if not isinstance(check, bool):
        _logger.warning(
            "settings.json: updates.check %r is not true or false; using %r",
            check, default.check,
        )
        return default
    return UpdateSettings(check=check)


def load_telemetry_settings(backup_root: Path) -> TelemetrySettings:
    """Load the telemetry section; anything but an explicit true is off."""
    section = _read_raw(settings_path(backup_root)).get("telemetry")
    enabled = section.get("enabled") if isinstance(section, dict) else None
    return TelemetrySettings(enabled=enabled is True)


def load_usage_settings(backup_root: Path) -> UsageSettings:
    """Load the usage section; missing/corrupt file → defaults, and a
    non-bool value → that key's default."""
    raw = _read_raw(settings_path(backup_root))
    section = raw.get("usage")
    default = UsageSettings()
    if not isinstance(section, dict):
        return default
    values = {}
    for spec in SETTING_SPECS.values():
        if spec.section != "usage":
            continue
        value = section.get(spec.json_key, spec.default)
        ok = isinstance(value, bool) if spec.kind == "bool" else (
            isinstance(value, int)
            and not isinstance(value, bool)
            and spec.lo <= value <= spec.hi
        )
        if not ok:
            _logger.warning(
                "settings.json: usage.%s must be true or false, got %r; using %r"
                if spec.kind == "bool"
                else "settings.json: usage.%s %r is invalid; using %r",
                spec.json_key, value, spec.default,
            )
            value = spec.default
        values[spec.field] = value
    return UsageSettings(**values)


def load_history_settings(backup_root: Path) -> HistorySettings:
    """Load the history section; a missing or invalid value → that key's default."""
    section = _read_raw(settings_path(backup_root)).get("history")
    default = HistorySettings()
    if not isinstance(section, dict):
        return default
    enabled = section.get("enabled")
    days = section.get("retentionDays")
    return HistorySettings(
        enabled=enabled if isinstance(enabled, bool) else default.enabled,
        retention_days=days if isinstance(days, int) and not isinstance(days, bool)
        and 1 <= days <= 3650 else default.retention_days,
    )


def load_notify_settings(backup_root: Path) -> NotifySettings:
    """Load the notify section; a missing, empty or non-string value → default."""
    raw = _read_raw(settings_path(backup_root))
    section = raw.get("notify")
    default = NotifySettings()
    if not isinstance(section, dict):
        return default
    values = {}
    for key, field_name in (("command", "command"), ("events", "events")):
        value = section.get(key)
        if value is None:
            continue
        if isinstance(value, str) and value.strip():
            values[field_name] = value.strip()
        else:
            _logger.warning(
                "settings.json: notify.%s must be a non-empty string, got %r; using %r",
                key, value, getattr(default, field_name),
            )
    step = section.get("spendStepUsd")
    if step is not None:
        if isinstance(step, (int, float)) and not isinstance(step, bool) and 0.01 <= float(step) <= 10000.0:
            values["spend_step_usd"] = float(step)
        else:
            _logger.warning(
                "settings.json: notify.spendStepUsd must be a number in [0.01, 10000], got %r; using %r",
                step, default.spend_step_usd,
            )
    return NotifySettings(**values)


def load_guard_settings(backup_root: Path) -> GuardSettings:
    """Read the ``guard`` section of ``settings.json``."""
    section = _read_raw(settings_path(backup_root)).get("guard")
    default = GuardSettings()
    if not isinstance(section, dict):
        return default
    values: dict[str, object] = {}
    port = section.get("port")
    if port is not None:
        if isinstance(port, int) and not isinstance(port, bool) and 1024 <= port <= 65535:
            values["port"] = port
        else:
            _logger.warning(
                "settings.json: guard.port must be an integer in [1024, 65535], got %r; using %r",
                port, default.port,
            )
    block = section.get("blockExtraUsage")
    if block is not None:
        if isinstance(block, bool):
            values["block_extra_usage"] = block
        else:
            _logger.warning(
                "settings.json: guard.blockExtraUsage must be true or false, got %r; using %r",
                block, default.block_extra_usage,
            )
    threshold = section.get("blockThreshold")
    if threshold is not None:
        if isinstance(threshold, (int, float)) and not isinstance(threshold, bool) and 50.0 <= float(threshold) <= 100.0:
            values["block_threshold"] = float(threshold)
        else:
            _logger.warning(
                "settings.json: guard.blockThreshold must be a number in [50, 100], got %r; using %r",
                threshold, default.block_threshold,
            )
    return GuardSettings(**values)


def _valid_peer_id(value: object) -> str:
    if not isinstance(value, str):
        raise ConfigError("burn peer id must be a string")
    cleaned = value.strip().lower()
    if not cleaned or not cleaned[0].isalnum() or any(
        not (ch.isalnum() or ch in "-_.") for ch in cleaned
    ):
        raise ConfigError(
            f"invalid burn peer id {value!r}; use lowercase letters, digits, '-', '_', or '.'"
        )
    return cleaned


def validate_burn_option_entry(entry: object) -> tuple[str, str | bool]:
    """Validate one T3 ModelSelection option dict ``{id, value}``."""
    if not isinstance(entry, dict):
        raise ConfigError("burn peer option must be an object with 'id' and 'value'")
    opt_id = entry.get("id")
    opt_val = entry.get("value")
    if not isinstance(opt_id, str) or not opt_id.strip():
        raise ConfigError("burn peer option 'id' must be a non-empty string")
    if isinstance(opt_val, bool):
        return (opt_id.strip(), opt_val)
    if isinstance(opt_val, str) and opt_val.strip():
        return (opt_id.strip(), opt_val.strip())
    raise ConfigError(
        f"burn peer option {opt_id!r} value must be a non-empty string or boolean"
    )


def parse_burn_option(raw: str) -> tuple[str, str | bool]:
    """Parse CLI ``key=value`` into a validated T3 option pair."""
    if "=" not in raw:
        raise ConfigError(f"invalid --option {raw!r}; expected key=value")
    key, val = raw.split("=", 1)
    key = key.strip()
    val_stripped = val.strip()
    if not key or not val_stripped:
        raise ConfigError(f"invalid --option {raw!r}; expected non-empty key=value")
    low = val_stripped.lower()
    if low == "true":
        return (key, True)
    if low == "false":
        return (key, False)
    return (key, val_stripped)


def validate_burn_peer_dict(raw: object) -> BurnPeer:
    """Strictly validate one peer entry from settings or CLI."""
    if not isinstance(raw, dict):
        raise ConfigError("burn peer entry must be a JSON object")
    peer_id = _valid_peer_id(raw.get("id"))
    provider = raw.get("provider")
    if not isinstance(provider, str) or provider.strip().lower() not in BURN_PROVIDERS:
        raise ConfigError(
            f"burn peer {peer_id!r} provider must be one of: {', '.join(BURN_PROVIDERS)}"
        )
    provider = provider.strip().lower()
    instance_id = raw.get("instanceId")
    if not isinstance(instance_id, str) or not instance_id.strip():
        raise ConfigError(f"burn peer {peer_id!r} instanceId must be a non-empty string")
    model = raw.get("model")
    if not isinstance(model, str) or not model.strip():
        raise ConfigError(f"burn peer {peer_id!r} model must be a non-empty string")
    raw_opts = raw.get("options", [])
    if raw_opts is None:
        raw_opts = []
    if not isinstance(raw_opts, list):
        raise ConfigError(f"burn peer {peer_id!r} options must be a list")
    options = tuple(validate_burn_option_entry(item) for item in raw_opts)
    raw_window = raw.get("modelWindow")
    if raw_window is None or raw_window == "":
        model_window = None
    elif isinstance(raw_window, str) and raw_window.strip():
        model_window = raw_window.strip()
    else:
        raise ConfigError(f"burn peer {peer_id!r} modelWindow must be a non-empty string")
    return BurnPeer(
        id=peer_id,
        provider=provider,
        instance_id=instance_id.strip(),
        model=model.strip(),
        options=options,
        model_window=model_window,
    )


def _read_burn_bool(section: dict, key: str, default: bool) -> bool:
    val = section.get(key)
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    _logger.warning("settings.json: burn.%s must be true or false, got %r; using %r", key, val, default)
    return default


def _read_burn_float(section: dict, key: str, default: float) -> float:
    spec = SETTING_SPECS[f"burn.{key}"]
    val = section.get(key)
    if val is None:
        return default
    if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
        num = float(val)
        if spec.lo is not None and spec.hi is not None and spec.lo <= num <= spec.hi:
            return num
    _logger.warning(
        "settings.json: burn.%s must be a number in [%s, %s], got %r; using %r",
        key, spec.lo, spec.hi, val, default,
    )
    return default


def _read_burn_int(section: dict, key: str, default: int) -> int:
    spec = SETTING_SPECS[f"burn.{key}"]
    val = section.get(key)
    if val is None:
        return default
    if isinstance(val, int) and not isinstance(val, bool):
        if spec.lo is not None and spec.hi is not None and spec.lo <= val <= spec.hi:
            return val
    _logger.warning(
        "settings.json: burn.%s must be an integer in [%s, %s], got %r; using %r",
        key, int(spec.lo) if spec.lo is not None else None,
        int(spec.hi) if spec.hi is not None else None,
        val, default,
    )
    return default


def load_burn_settings(backup_root: Path) -> BurnSettings:
    """Load the ``burn`` section; missing/corrupt/bad fields degrade safely to defaults."""
    section = _read_raw(settings_path(backup_root)).get("burn")
    default = BurnSettings()
    if not isinstance(section, dict):
        return default
    enabled = _read_burn_bool(section, "enabled", default.enabled)
    t3_sync = _read_burn_bool(section, "t3Sync", default.t3_sync)
    min_unused = _read_burn_float(section, "minUnusedPct", default.min_unused_pct)
    min_gain = _read_burn_float(section, "minUrgencyGain", default.min_urgency_gain)
    min_hold = _read_burn_int(section, "minHoldSeconds", default.min_hold_seconds)
    override_cd = _read_burn_int(
        section,
        "manualOverrideCooldownSeconds",
        default.manual_override_cooldown_seconds,
    )
    raw_home = section.get("homePeer")
    if raw_home is None:
        home_peer = None
    elif isinstance(raw_home, str) and raw_home.strip():
        home_peer = raw_home.strip().lower()
    else:
        _logger.warning("settings.json: burn.homePeer must be a non-empty string; ignoring")
        home_peer = None
    raw_t3_path = section.get("t3SettingsPath")
    if raw_t3_path is None:
        t3_settings_path = None
    elif isinstance(raw_t3_path, str) and raw_t3_path.strip():
        t3_settings_path = raw_t3_path.strip()
    else:
        _logger.warning("settings.json: burn.t3SettingsPath must be a non-empty string; ignoring")
        t3_settings_path = None
    peers: list[BurnPeer] = []
    seen_ids: set[str] = set()
    raw_peers = section.get("peers")
    if raw_peers is not None:
        if not isinstance(raw_peers, list):
            _logger.warning("settings.json: burn.peers must be a list; ignoring")
        else:
            for item in raw_peers:
                try:
                    peer = validate_burn_peer_dict(item)
                except ConfigError as exc:
                    _logger.warning("settings.json: skipping invalid burn peer (%s)", exc)
                    continue
                if peer.id in seen_ids:
                    _logger.warning(
                        "settings.json: skipping duplicate burn peer id %r", peer.id
                    )
                    continue
                seen_ids.add(peer.id)
                peers.append(peer)
    return BurnSettings(
        enabled=enabled,
        home_peer=home_peer,
        min_unused_pct=min_unused,
        min_urgency_gain=min_gain,
        min_hold_seconds=min_hold,
        manual_override_cooldown_seconds=override_cd,
        t3_sync=t3_sync,
        t3_settings_path=t3_settings_path,
        peers=tuple(peers),
    )


def save_burn_peers(backup_root: Path, peers: Sequence[BurnPeer]) -> None:
    """Validate and persist ``burn.peers`` inside the active settings write path."""
    validated: list[BurnPeer] = []
    seen: set[str] = set()
    for peer in peers:
        checked = validate_burn_peer_dict(peer.to_json())
        if checked.id in seen:
            raise ConfigError(f"duplicate burn peer id {checked.id!r}")
        seen.add(checked.id)
        validated.append(checked)
    path = settings_write_path(backup_root)
    with settings_lock(backup_root):
        raw = _read_raw_for_write(path)
        raw["schemaVersion"] = raw.get("schemaVersion", SETTINGS_SCHEMA_VERSION)
        section = raw.get("burn")
        if not isinstance(section, dict):
            section = {}
        section["peers"] = [p.to_json() for p in validated]
        raw["burn"] = section
        atomic_write_json(path, raw)


def save_settings(backup_root: Path, settings: AutoSwitchSettings) -> None:
    """Write the autoswitch section, preserving unknown keys and sections."""
    path = settings_write_path(backup_root)
    with settings_lock(backup_root):
        raw = _read_file(path)
        raw["schemaVersion"] = raw.get("schemaVersion", SETTINGS_SCHEMA_VERSION)
        section = raw.get("autoswitch")
        if not isinstance(section, dict):
            section = {}
        for field, json_key in _AUTOSWITCH_KEYS.items():
            section[json_key] = getattr(settings, field)
        raw["autoswitch"] = section
        atomic_write_json(path, raw)


def setting_spec(dotted_key: str) -> SettingSpec:
    """Look up a spec by dotted key; unknown keys raise with the valid list."""
    spec = SETTING_SPECS.get(dotted_key)
    if spec is None:
        raise ConfigError(
            f"unknown setting '{dotted_key}'\n"
            f"Valid keys: {', '.join(SETTING_SPECS)}"
        )
    return spec


_BOOL_WORDS = {
    "true": True, "1": True, "yes": True, "on": True,
    "false": False, "0": False, "no": False, "off": False,
}


def parse_setting_value(spec: SettingSpec, raw_value: str):
    """Strictly parse a CLI-provided string for `cswap config set`.

    Unlike the forgiving clamp on load, out-of-range or mistyped values raise
    ConfigError so the user learns about the problem when setting the value,
    not by silently degraded behavior at `cswap auto` time.
    """
    if spec.kind == "bool":
        # Never bool(str): bool("false") is True.
        parsed = _BOOL_WORDS.get(raw_value.strip().lower())
        if parsed is None:
            raise ConfigError(
                f"{spec.dotted} expects true or false (or 1/0, yes/no, on/off), "
                f"got '{raw_value}'"
            )
        return parsed
    if spec.kind == "choice":
        if raw_value not in spec.choices:
            raise ConfigError(
                f"{spec.dotted} must be one of: {', '.join(spec.choices)}"
            )
        return raw_value
    if spec.kind == "string":
        value = raw_value.strip()
        if not value:
            raise ConfigError(
                f"{spec.dotted} expects a non-empty value; use "
                f"'ccswap config unset {spec.dotted}' to clear it"
            )
        return value
    if spec.kind == "model_thresholds":
        if spec.dotted == "autoswitch.weeklyCaps":
            value = parse_model_thresholds_strict(raw_value, spec.dotted, "3=60")
            if not all(_is_slot_name(name) for name, _ in parse_model_thresholds(value)):
                raise ConfigError(
                    f"{spec.dotted} names accounts by slot number, e.g. 3=60"
                )
            return value
        return parse_model_thresholds_strict(raw_value)
    kind = "float" if spec.kind == "optional_float" else spec.kind
    try:
        value = int(raw_value) if kind == "int" else float(raw_value)
    except ValueError:
        noun = "an integer" if kind == "int" else "a number"
        # An optional number has no spelling for "unset" here; point at the
        # command that clears it instead of leaving "none" as a dead end.
        hint = (
            f"; use 'ccswap config unset {spec.dotted}' to clear it"
            if spec.default is None
            else ""
        )
        raise ConfigError(
            f"{spec.dotted} expects {noun}, got '{raw_value}'{hint}"
        ) from None
    if not spec.lo <= value <= spec.hi:
        raise ConfigError(
            f"{spec.dotted} must be between {format_setting_value(spec.lo)} "
            f"and {format_setting_value(spec.hi)}"
        )
    return value


def format_setting_value(value) -> str:
    """Render a settings value the way settings.json writes it."""
    if value is None:
        return "(none)"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _read_raw_for_write(path: Path) -> dict:
    """Raw read for the config write path: a corrupt file errors, never {}.

    ``_read_raw``'s degrade-to-defaults is right for reads, but a
    read-modify-write starting from ``{}`` would replace a malformed (and
    maybe hand-recoverable) file with a near-empty one.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as e:
        raise ConfigError(f"could not read {path}: {e}") from e
    try:
        raw = json.loads(text.strip() or "{}")  # a touched, empty file is {}
    except json.JSONDecodeError as e:
        raise ConfigError(
            f"{path} is not valid JSON ({e}); fix or delete it before "
            "changing settings"
        ) from e
    if not isinstance(raw, dict):
        raise ConfigError(
            f"{path} is not a JSON object; fix or delete it before "
            "changing settings"
        )
    return _split_quota_preferences(raw)


def set_setting(backup_root: Path, dotted_key: str, raw_value: str):
    """Validate and persist one key for `cswap config set`; returns the value.

    Writes only the given key (plus schemaVersion) — deliberately not
    ``save_settings``, which writes every known key and would freeze the
    current defaults into the file, pinning users to them if a later version
    changes a default. Unknown keys and sections in the file survive.
    """
    spec = setting_spec(dotted_key)
    value = parse_setting_value(spec, raw_value)
    if dotted_key in ACTION_KEYS:
        from ccswap.claude_integration import set_enabled

        set_enabled(backup_root, dotted_key, value)
        return value
    path = settings_write_path(backup_root)
    if spec.section == "menubar" and not isinstance(_read_raw_for_write(path).get("menubar"), dict):
        # Creating the section would skip the one-time import for good.
        # Outside the lock: the import writes through save_menubar_settings.
        _import_legacy_menubar(backup_root)
    with settings_lock(backup_root):
        raw = _read_raw_for_write(path)
        raw["schemaVersion"] = raw.get("schemaVersion", SETTINGS_SCHEMA_VERSION)
        section = raw.get(spec.section)
        if not isinstance(section, dict):
            section = {}
        section[spec.json_key] = value
        raw[spec.section] = section
        before = _snapshot(path)
        atomic_write_json(path, raw)
        if dotted_key == DISABLE_ACCOUNT_DIALOG_KEY:
            _mirror_account_dialog(path, before, value)
    return value


def _snapshot(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def _mirror_account_dialog(path: Path, before: str | None, value: bool) -> None:
    """Carry the choice into Claude Code's settings; undo our own write if that fails."""
    from ccswap.claude_integration import apply_disable_account_dialog

    try:
        apply_disable_account_dialog(value)
    except (ConfigError, OSError):
        if before is None:
            path.unlink(missing_ok=True)
        else:
            atomic_write_text(path, before, mode=0o600)
        raise


def unset_setting(backup_root: Path, dotted_key: str) -> bool:
    """Remove one key from the file writes land in; False if not set there (no write)."""
    spec = setting_spec(dotted_key)
    path = settings_write_path(backup_root)
    with settings_lock(backup_root):
        raw = _read_raw_for_write(path)
        section = raw.get(spec.section)
        if not isinstance(section, dict) or spec.json_key not in section:
            return False
        raw["schemaVersion"] = raw.get("schemaVersion", SETTINGS_SCHEMA_VERSION)
        was = section[spec.json_key]
        del section[spec.json_key]
        # An empty menubar section stays: its absence means "import the old
        # menubar_settings.json", which would bring back values just cleared.
        if not section and spec.section != "menubar":
            del raw[spec.section]
        before = _snapshot(path)
        atomic_write_json(path, raw)
        # Only a stored "true" is ours to take back out of Claude Code's file.
        if dotted_key == DISABLE_ACCOUNT_DIALOG_KEY and was is True:
            _mirror_account_dialog(path, before, False)
    return True


def effective_settings(
    backup_root: Path, only: str | None = None
) -> list[tuple[SettingSpec, object, bool]]:
    """(spec, effective value, explicitly set?) per key, in registry order.

    "Set" means the key is present in the merged settings.json plus
    settings.local.json — an explicit value equal to the default still counts
    — so `ccswap config`'s "(default)" marker reflects the files, not value
    equality. Action keys report Claude Code's
    live state instead, "set" when on. ``only`` limits the rows to one key,
    so a single lookup doesn't shell out to `claude plugin list` for nothing.
    """
    from ccswap.claude_integration import is_enabled

    raw = _read_raw(settings_path(backup_root))
    loaded = {
        "autoswitch": load_settings(backup_root),
        "ui": load_ui_settings(backup_root),
        "credentials": load_credential_settings(backup_root),
        "claude": load_claude_settings(backup_root),
        "run": load_run_settings(backup_root),
        "updates": load_update_settings(backup_root),
        "usage": load_usage_settings(backup_root),
        "menubar": load_menubar_settings(backup_root),
        "telemetry": load_telemetry_settings(backup_root),
        "notify": load_notify_settings(backup_root),
        "guard": load_guard_settings(backup_root),
        "history": load_history_settings(backup_root),
        "burn": load_burn_settings(backup_root),
    }
    rows = []
    for spec in SETTING_SPECS.values():
        if only is not None and spec.dotted != only:
            continue
        if spec.dotted in ACTION_KEYS:
            value = is_enabled(spec.dotted)
            rows.append((spec, value, value))
            continue
        section = raw.get(spec.section)
        is_set = isinstance(section, dict) and spec.json_key in section
        rows.append((spec, getattr(loaded[spec.section], spec.field), is_set))
    return rows


def merged_with_cli(settings: AutoSwitchSettings, args) -> AutoSwitchSettings:
    """Overlay non-None CLI overrides (argparse Namespace) onto settings."""
    overrides = {}
    for attr, field in (
        ("threshold", "threshold"),
        ("weekly_threshold", "weekly_threshold"),
        ("interval", "interval_seconds"),
        ("cooldown", "cooldown_seconds"),
        ("include_api_key_accounts", "include_api_key_accounts"),
        ("model", "model"),
        ("strategy", "strategy"),
        ("threshold_5h", "threshold_5h"),
        ("threshold_7d", "threshold_7d"),
        ("model_thresholds", "model_thresholds"),
        ("antigravity", "antigravity"),
        ("codex", "codex_auto"),
    ):
        value = getattr(args, attr, None)
        if value is not None:
            overrides[field] = value
    if not overrides:
        return settings
    return _clamped(dataclasses.replace(settings, **overrides))


def atomic_write_json(path: Path, data: dict) -> None:
    """Atomically write JSON with the backup dir's 0600/0700 modes.

    Shared by settings.json and the autoswitch state file (and any future
    machine-local state files beside them).

    **Writes THROUGH a symlink, never over it.** A rename swaps a directory
    ENTRY and does not follow links, so renaming onto a symlinked path
    DETACHES the link: the write succeeds, the content is right, and the
    link target silently stops receiving updates — until something restores
    the link (a dotfiles deploy), taking every change written since with
    it. Same shape as #192/#193, which fixed ``session.py``'s own writer;
    this is the shared JSON writer. Three consequences, each deliberate:

    - A DANGLING link still writes where it points; linking a path is a
      request to write there.
    - The temp file is created beside the RESOLVED target, so the rename
      stays on one filesystem and remains atomic (beside the LINK it would
      hit EXDEV whenever the target lives on another mount).
    - The 0700 hardening stays on the directory cswap owns. Applying it to
      the resolved parent would narrow a directory belonging to something
      else, and raise ``PermissionError`` outright when that parent is not
      ours to chmod. The written file still gets 0600, and ``mkstemp``
      creates it 0600 to begin with, so the secret is never exposed.
    """
    target = publish_target(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        # `path.parent`, NOT the target's: see the docstring.
        os.chmod(path.parent, 0o700)
    atomic_write_text(target, json.dumps(data, indent=2))
