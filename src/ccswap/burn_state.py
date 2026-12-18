"""Persisted runtime state for cross-provider burn routing.

Stored at ``<backup_root>/burn_state.json`` separately from ``settings.json`` so
polling ticks never rewrite user configuration. Short-lived read-modify-write
transactions take ``burn_state.lock``, separate from the daemon's lifetime lock
``burn_autoswitch.lock``.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ccswap.locking import FileLock
from ccswap.settings import atomic_write_json

STATE_SCHEMA_VERSION = 1
STATE_FILENAME = "burn_state.json"
STATE_LOCK_FILENAME = "burn_state.lock"
DAEMON_LOCK_FILENAME = "burn_autoswitch.lock"

_logger = logging.getLogger("ccswap")


@dataclass(frozen=True)
class BurnState:
    """Mutable runtime state persisted between burn evaluation / sync ticks."""

    active_peer: str | None = None
    switched_at: float | None = None
    last_written_default: dict[str, Any] | None = None
    last_written_fallback_set: bool = False
    last_written_fallback: dict[str, Any] | None = None
    manual_override_until: float | None = None
    manual_override_observed_set: bool = False
    manual_override_observed: dict[str, Any] | None = None
    last_diagnostic: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "schemaVersion": STATE_SCHEMA_VERSION,
            "activePeer": self.active_peer,
            "switchedAt": self.switched_at,
            "lastWrittenDefault": self.last_written_default,
            "lastWrittenFallbackSet": self.last_written_fallback_set,
            "lastWrittenFallback": self.last_written_fallback,
            "manualOverrideUntil": self.manual_override_until,
            "manualOverrideObservedSet": self.manual_override_observed_set,
            "manualOverrideObserved": self.manual_override_observed,
            "lastDiagnostic": self.last_diagnostic,
        }


def burn_state_path(backup_root: Path) -> Path:
    return Path(backup_root) / STATE_FILENAME


def burn_lock_path(backup_root: Path) -> Path:
    return Path(backup_root) / STATE_LOCK_FILENAME


def burn_daemon_lock_path(backup_root: Path) -> Path:
    return Path(backup_root) / DAEMON_LOCK_FILENAME


def burn_state_lock(backup_root: Path) -> FileLock:
    return FileLock(burn_lock_path(backup_root))


def _opt_str(val: object) -> str | None:
    return val if isinstance(val, str) and val else None


def _opt_float(val: object) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    return float(val)


def _opt_dict(val: object) -> dict[str, Any] | None:
    return val if isinstance(val, dict) else None


def load_burn_state(backup_root: Path) -> BurnState:
    """Load ``burn_state.json``; missing or corrupt files return empty ``BurnState``."""
    path = burn_state_path(backup_root)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return BurnState()
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        _logger.warning("Could not read %s (%s); starting with empty burn state", path, exc)
        return BurnState()
    if not isinstance(raw, dict):
        _logger.warning("%s is not a JSON object; starting with empty burn state", path)
        return BurnState()
    return BurnState(
        active_peer=_opt_str(raw.get("activePeer")),
        switched_at=_opt_float(raw.get("switchedAt")),
        last_written_default=_opt_dict(raw.get("lastWrittenDefault")),
        last_written_fallback_set=bool(raw.get("lastWrittenFallbackSet", False)),
        last_written_fallback=_opt_dict(raw.get("lastWrittenFallback")),
        manual_override_until=_opt_float(raw.get("manualOverrideUntil")),
        manual_override_observed_set=bool(raw.get("manualOverrideObservedSet", False)),
        manual_override_observed=_opt_dict(raw.get("manualOverrideObserved")),
        last_diagnostic=_opt_str(raw.get("lastDiagnostic")),
    )


def save_burn_state(backup_root: Path, state: BurnState) -> None:
    """Atomically persist ``burn_state.json`` inside ``backup_root``."""
    atomic_write_json(burn_state_path(backup_root), state.to_json())
