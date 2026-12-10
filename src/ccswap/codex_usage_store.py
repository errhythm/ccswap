"""Sanitized Codex quota snapshots for consumers that only read files."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ccswap.codex_usage import _iso_timestamp, _number
from ccswap.exceptions import ConfigError, LockError
from ccswap import usage_history
from ccswap.fsutil import atomic_write_text
from ccswap.locking import FileLock
from ccswap.usage_store import UsageEntry

if TYPE_CHECKING:
    from ccswap.codex import CodexAccountSwitcher


# Snapshots are normally about 0.5 KiB; bound I/O while holding .usage.lock.
_MAX_SNAPSHOT_BYTES = 64 * 1024
# Unix seconds from 1970 through year 9999 (exclusive upper bound).
_UNIX_TIME_LIMIT = 253_402_300_800
# Tolerate one day of clock skew relative to publication time.
_CLOCK_SKEW_S = 24 * 60 * 60


_ERROR_CLASSES = frozenset({
    "CodexUsageError", "ClaudeSwitchError", "ConfigError", "SwitchError", "SessionError",
    "LockError", "AccountNotFoundError", "CredentialError", "CredentialReadError",
    "CredentialWriteError", "OSError", "FileNotFoundError", "PermissionError", "TimeoutError",
    "ConnectionError", "ConnectionAbortedError", "ConnectionRefusedError", "ConnectionResetError",
    "BrokenPipeError", "HTTPException", "NotConnected", "InvalidURL", "UnknownProtocol",
    "UnknownTransferEncoding", "UnimplementedFileMode", "IncompleteRead", "ImproperConnectionState",
    "CannotSendRequest", "CannotSendHeader", "ResponseNotReady", "BadStatusLine", "LineTooLong",
    "RemoteDisconnected",
})


def _error_class(value: object) -> str:
    return value if isinstance(value, str) and value in _ERROR_CLASSES else "Exception"


def _read_snapshot(path: Path) -> dict[str, Any]:
    """Treat malformed optional cache files as missing, including parser limits."""
    try:
        with path.open("rb", buffering=0) as stream:
            raw = stream.read(_MAX_SNAPSHOT_BYTES + 1)
        if len(raw) > _MAX_SNAPSHOT_BYTES:
            return {}
        data = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _attempt_timestamp(value: object, published_at: float) -> float | None:
    """Reject invalid or implausibly future timestamps before ordering attempts."""
    number = _number(value)
    if (number is not None and 0 <= number < _UNIX_TIME_LIMIT
            and number <= published_at + _CLOCK_SKEW_S):
        return number
    return None


def _boolean(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def _label(value: object) -> str:
    return value if isinstance(value, str) else ""


def _integer(value: object) -> int | None:
    number = _number(value)
    return int(number) if number is not None and number >= 0 and number.is_integer() else None


def _fields(value: object, fields: dict[str, Any]) -> dict[str, Any] | None:
    """Copy only named, typed values, including when retaining an old file."""
    if not isinstance(value, dict):
        return None
    result = {key: convert(value.get(key)) for key, convert in fields.items()}
    return {key: value for key, value in result.items() if value is not None} or None


def _measurement(record: dict[str, Any], published_at: float) -> dict[str, Any]:
    fetched_at = _attempt_timestamp(record.get("fetchedAt"), published_at)
    if fetched_at is None:
        record = {}
    windows = record.get("windows")
    windows = windows if isinstance(windows, dict) else {}
    return {
        "fetchedAt": fetched_at,
        "windows": {
            name: window for name in ("weekly", "fiveHour")
            if (window := _fields(windows.get(name), {
                "usedPercent": _number, "windowMinutes": _integer,
                "resetsAt": _iso_timestamp,
            })) is not None and "usedPercent" in window
        },
        "credits": _fields(record.get("credits"), {
            "hasCredits": _boolean, "unlimited": _boolean, "balance": _number,
        }),
        "allowance": _fields(record.get("allowance"), {
            "remaining": _number, "limit": _number, "resetsAt": _iso_timestamp,
            "limitReached": _boolean,
        }),
        "bankedResets": _fields(record.get("bankedResets"), {
            "count": _integer, "earliestExpiry": _iso_timestamp,
        }),
    }


def _renamed(value: object, fields: dict[str, str]) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    return {target: value.get(source) for source, target in fields.items()}


def _snapshot(entry: UsageEntry, published_at: float) -> dict[str, Any]:
    usage = entry.last_good or {}
    windows = {}
    # Use the client's duration classification, including its legacy fallback
    # for responses without durations; primary/secondary position is not a label.
    for source, target, minutes in (("weekly", "weekly", 10080), ("five_hour", "fiveHour", 300)):
        if isinstance(usage.get(source), dict):
            windows[target] = dict(_renamed(usage[source], {
                "pct": "usedPercent", "resets_at": "resetsAt",
            }), windowMinutes=minutes)
    return _measurement({
        "fetchedAt": entry.fetched_at,
        "windows": windows,
        "credits": _renamed(usage.get("credits"), {
            "has_credits": "hasCredits", "unlimited": "unlimited", "balance": "balance",
        }),
        "allowance": _renamed(usage.get("credit_allowance"), {
            "remaining": "remaining", "limit": "limit", "resets_at": "resetsAt",
            "limit_reached": "limitReached",
        }),
        "bankedResets": _renamed(usage.get("reset_credits"), {
            "available": "count", "expires_at": "earliestExpiry",
        }),
    }, published_at)


def write_usage(
    switcher: CodexAccountSwitcher, number: str, account: dict[str, Any] | None,
    entry: UsageEntry, attempted_at: float, error: Exception | None = None,
) -> None:
    """Best-effort publication; never change the in-memory serving policy.

    The cache lock also covers removal. Recheck the roster under it so a fetch
    finishing after removal/replacement cannot publish the old slot's usage.
    No account-store lock or credential read is needed here.
    """
    if account is None or not account.get("usageGeneration"):
        return
    recorded: tuple[dict[str, Any], float, float | None] | None = None
    try:
        with FileLock(switcher.provider_dir / ".usage.lock", timeout=0):
            if switcher._read_sequence()["accounts"].get(number) != account:
                return
            # A fetch can resume days after starting (e.g. laptop sleep).
            # Validate plausibility against one current clock sample; attempt
            # timestamps still determine ordering independently of completion.
            published_at = time.time()
            path = switcher.provider_dir / f"usage-{number}.json"
            previous = _read_snapshot(path)
            if (previous.get("schemaVersion") != 1 or previous.get("number") != int(number)
                    or previous.get("slotGeneration") != account["usageGeneration"]):
                previous = {}
            # A failed fetch's in-memory last_good is not generation-tagged.
            # Only the matching disk snapshot can supply retained measurements.
            measurement = _measurement(previous, published_at)
            previous_at = measurement["fetchedAt"]
            previous_error = previous.get("lastError")
            error_at = (_attempt_timestamp(previous_error.get("attemptedAt"), published_at)
                        if isinstance(previous_error, dict) else None)
            last_error = ({"class": _error_class(previous_error.get("class")),
                           "attemptedAt": error_at} if error_at is not None else None)
            if error is None:
                fetched_at = _attempt_timestamp(entry.fetched_at, published_at)
                if fetched_at is not None and (previous_at is None or fetched_at >= previous_at):
                    measurement = _snapshot(entry, published_at)
                    recorded = (entry.last_good or {}, fetched_at, previous_at)
                if error_at is None or attempted_at >= error_at:
                    last_error = None
            elif (previous_at is None or attempted_at > previous_at) and (
                    error_at is None or attempted_at >= error_at):
                last_error = {"class": _error_class(type(error).__name__),
                              "attemptedAt": attempted_at}
            record = {
                "schemaVersion": 1,
                "number": int(number),
                "slotGeneration": account["usageGeneration"],
                "email": _label(account.get("email")),
                "planType": _label(account.get("planType")),
                **measurement,
                "lastError": last_error,
            }
            atomic_write_text(path, json.dumps(record, indent=2, allow_nan=False) + "\n",
                              follow_symlinks=False)
    except (OSError, LockError, ConfigError):
        # Quota collection remains usable on read-only disks or a busy cache.
        return
    if recorded is not None:
        usage_history.record(switcher.provider_dir, "codex", number, history_id(account), *recorded)


def history_id(account: dict[str, Any]) -> str:
    """Usage-history id: seats in one workspace share accountId, so the login is in it too."""
    return usage_history.hashed_id(f"{account.get('email') or ''}\n{account.get('accountId') or ''}")


def remove_usage_locked(provider_dir: Path, number: str) -> None:
    """Invalidate a snapshot; caller must hold the store and usage locks."""
    (provider_dir / f"usage-{number}.json").unlink(missing_ok=True)


def read_usage(
    provider_dir: Path, number: str, account: dict[str, Any], now: float,
) -> UsageEntry:
    """Read a slot's published snapshot back as a ``UsageEntry``, without any
    credential access or network. For ``list --json``, which stays read-only:
    its numbers are as fresh as the last fetch by ``codex usage``, ``codex
    auto`` or the TUI. A snapshot from a replaced slot reads as empty."""
    snapshot = _read_snapshot(provider_dir / f"usage-{number}.json")
    if (snapshot.get("schemaVersion") != 1 or snapshot.get("number") != int(number)
            or not account.get("usageGeneration")
            or snapshot.get("slotGeneration") != account["usageGeneration"]):
        return UsageEntry()
    measurement = _measurement(snapshot, now)
    usage: dict[str, Any] = {}
    for source, target in (("fiveHour", "five_hour"), ("weekly", "weekly")):
        window = measurement["windows"].get(source)
        if window is not None:
            usage[target] = _renamed(window, {"usedPercent": "pct", "resetsAt": "resets_at"})
    for source, target, fields in (
        ("credits", "credits", {"hasCredits": "has_credits", "unlimited": "unlimited",
                                "balance": "balance"}),
        ("allowance", "credit_allowance", {"remaining": "remaining", "limit": "limit",
                                           "resetsAt": "resets_at",
                                           "limitReached": "limit_reached"}),
        ("bankedResets", "reset_credits", {"count": "available",
                                           "earliestExpiry": "expires_at"}),
    ):
        if measurement[source] is not None:
            usage[target] = {key: value for key, value in _renamed(measurement[source], fields).items()
                             if value is not None}
    if "reset_credits" in usage and "available" not in usage["reset_credits"]:
        del usage["reset_credits"]  # usage_to_json requires the count
    fetched_at = measurement["fetchedAt"]
    error = snapshot.get("lastError")
    return UsageEntry(
        last_good=usage if fetched_at is not None and usage else None,
        fetched_at=fetched_at,
        age_s=max(0.0, now - fetched_at) if fetched_at is not None else None,
        last_error=_error_class(error.get("class")) if isinstance(error, dict) else None,
    )
