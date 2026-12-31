"""Isolated per-account OpenCode Google AI Ultra custody, spend/402 tracking, and runner."""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import urllib.parse
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ccswap import paths
from ccswap.exceptions import ClaudeSwitchError, LockError
from ccswap.fsutil import atomic_write_text, stat_stamp
from ccswap.json_output import (
    SCHEMA_VERSION,
    USAGE_PILOT_EXPIRED,
    USAGE_REFRESH_CONFLICT,
    usage_row_fields,
)
from ccswap.locking import FileLock
from ccswap.models import AccountSnapshot, AccountsSnapshot, check_shown
from ccswap.notify import EventNotifier
from ccswap.pace import iso_utc
from ccswap.settings import load_ui_settings
from ccswap.usage_store import UsageEntry

try:  # POSIX only; on Windows the provider lists nothing and refuses to run.
    import fcntl
    import pwd
except ImportError:  # pragma: no cover - exercised on Windows
    fcntl = None  # type: ignore[assignment]
    pwd = None  # type: ignore[assignment]

PROVIDER_ID = "opencode-ultra"
PROVIDER_LABEL = "OpenCode"
INTEGRATION_ID = "google-ai-plan"
DEFAULT_MODEL = "google-ai-plan/gemini-4-neon"
CANARY_MODEL = "google-ai-plan/gemini-3.5-flash-lite"
WINDOW_30D_S = 30 * 86400
_DB_BUSY_READ_MS = 1000
_DB_BUSY_WRITE_MS = 5000
_CANARY_TIMEOUT_S = 60.0
_LOCK_TIMEOUT_S = 30.0
# A client wrapper must hand every argument it receives to the runner after ``--``.
_WRAPPER_FORWARDS_ARGS_RE = re.compile(r'opencode-ultra\s+run\b[^\n]*\s--\s+"\$@"[ \t]*(?:#[^\n]*)?$', re.M)

CLEAN_OPENCODE_CONFIG = {
    "$schema": "https://opencode.ai/config.json",
    "model": DEFAULT_MODEL,
}

ISOLATED_OPENCODE_FLAGS: dict[str, str] = {
    "OPENCODE_DISABLE_AUTOUPDATE": "1",
    "OPENCODE_DISABLE_CLAUDE_CODE": "1",
    "OPENCODE_DISABLE_CLAUDE_CODE_SKILLS": "1",
    "OPENCODE_DISABLE_CLAUDE_CODE_PROMPT": "1",
    "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
}

# USD per 1M tokens: (input, cache_read, cache_write, output).
# Reasoning tokens are billed at the output rate.
MODEL_RATES_PER_1M: dict[str, tuple[float, float, float, float]] = {
    "gemini-4-argon": (6.00, 0.30, 6.00, 30.00),
    "gemini-4-carbon": (4.00, 0.20, 4.00, 20.00),
    "gemini-4-neon": (3.00, 0.15, 3.00, 15.00),
    "gemini-4-hydrogen": (0.50, 0.025, 0.50, 2.50),
    "gemini-3.5-flash-lite": (0.10, 0.01, 0.10, 0.40),
    "gemini-flash-lite-latest": (0.10, 0.01, 0.10, 0.40),
}
DEFAULT_FALLBACK_RATES: tuple[float, float, float, float] = MODEL_RATES_PER_1M["gemini-4-carbon"]

_ALLOWANCE_402_RE = re.compile(
    r"reached\s+your\s+monthly\s+google\s+ai\s+ultra\s+allowance",
    re.IGNORECASE,
)
_RESETS_IN_RE = re.compile(
    r"it\s+resets\s+in\s+((?:\d+d\s*\d+h(?:\s*\d+m)?|\d+h\s*\d+m|\d+[dhms](?:\s*\d+[dhms])*))",
    re.IGNORECASE,
)
_DURATION_PART_RE = re.compile(r"(\d+)\s*([dhms])", re.IGNORECASE)
_INELIGIBLE_RE = re.compile(
    r"doesn['’]t\s+have\s+an\s+eligible\s+google\s+ai\s+ultra\s+plan",
    re.IGNORECASE,
)
# Ultra slots run a clean config: no plugins that could reroute or wrap requests.
_FORBIDDEN_CONFIG_TOKENS = ('"plugin"', '"plugins"')


class OpenCodeUltraError(ClaudeSwitchError):
    """Fixed, secret-free diagnostic for OpenCode Ultra custody and runtime."""


def _require_posix(action: str) -> None:
    if fcntl is None:
        raise OpenCodeUltraError(f"OpenCode Ultra cannot {action} on this platform (needs macOS or Linux)")


@dataclass(frozen=True)
class OpenCodeUltraExhaustedEvent:
    """Notification event emitted when an OpenCode Ultra account hits HTTP 402."""

    slot: str
    email: str
    sub_hash: str
    resets_at: str | None
    learned_cap_usd: float | None
    kind: str = "account-exhausted"
    dry_run: bool = False

    @property
    def dedup_key(self) -> str:
        return f"opencode-ultra:{self.slot}:{self.sub_hash}:402"

    def human(self, _mode=None) -> str:
        cap = f" (30d spend ~${self.learned_cap_usd:.2f})" if self.learned_cap_usd is not None else ""
        reset = f", resets {self.resets_at}" if self.resets_at else ""
        return f"Account {self.slot} ({self.email}) reached monthly Google AI Ultra allowance{cap}{reset}"

    def to_json(self) -> dict[str, Any]:
        return {
            "schemaVersion": SCHEMA_VERSION,
            "event": self.kind,
            "ts": iso_utc(time.time()),
            "slot": int(self.slot),
            "email": self.email,
            "dedupKey": self.dedup_key,
            "resetsAt": self.resets_at,
            "learnedCapUsd": self.learned_cap_usd,
        }


def _allowance_402(ts_s: float, message: str) -> tuple[float, str, str, bool]:
    """``(at, resets_at, message, reset_is_estimated)`` for a spent-allowance error."""
    delta_s = parse_reset_countdown_seconds(message)
    estimated = delta_s is None
    return ts_s, iso_utc(ts_s + (86400 if estimated else delta_s)), message, estimated


def _iso_utc_ms(epoch_s: float) -> str:
    return iso_utc(epoch_s, "milliseconds")


def _parse_iso_ts(value: object) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (ValueError, OverflowError):
        return None


def _epoch_s(ts: object) -> float | None:
    if isinstance(ts, bool) or not isinstance(ts, (int, float)) or not math.isfinite(ts):
        return None
    val = float(ts)
    if val <= 0:
        return None
    return val / 1000.0 if val > 1e12 else val


def parse_reset_countdown_seconds(text: str) -> int | None:
    """Parse ``It resets in 4d 3h`` / ``2h 15m`` / ``45m`` into seconds."""
    if not text:
        return None
    match = _RESETS_IN_RE.search(text)
    if not match:
        return None
    total = 0
    found = False
    units = {"d": 86400, "h": 3600, "m": 60, "s": 1}
    for amount, unit in _DURATION_PART_RE.findall(match.group(1)):
        total += int(amount) * units[unit.lower()]
        found = True
    return total if found and total > 0 else None


def compute_dpop_thumbprint(dpop_key: Mapping[str, Any]) -> str:
    """Compute RFC 7638-style SHA-256 thumbprint of public ES256 JWK fields (never private `d`)."""
    canonical = json.dumps(
        {
            "crv": str(dpop_key.get("crv", "")),
            "kty": str(dpop_key.get("kty", "")),
            "x": str(dpop_key.get("x", "")),
            "y": str(dpop_key.get("y", "")),
        },
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _sub_hash(sub: str) -> str:
    return hashlib.sha256(sub.encode("utf-8")).hexdigest()[:12]


def _slug_from_email(email: str) -> str:
    local = email.split("@", 1)[0].strip().lower()
    cleaned = "".join(c if c.isalnum() or c in "._-" else "_" for c in local).strip("._-")
    return (cleaned or "account")[:32]


def _refuse_real_home_write(target: Path) -> None:
    """Block any write under the real OS user home while pytest is active."""
    if not os.environ.get("PYTEST_CURRENT_TEST") or pwd is None:
        return
    try:
        real_home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    except (KeyError, OSError):
        return
    try:
        resolved = target.resolve()
    except OSError:
        resolved = Path(os.path.abspath(str(target)))
    tmp_root = Path(tempfile.gettempdir()).resolve()
    if resolved.is_relative_to(tmp_root):
        return
    if resolved == real_home or resolved.is_relative_to(real_home):
        raise OpenCodeUltraError(
            f"Refusing to write inside real user home ({real_home}) while PYTEST_CURRENT_TEST is set"
        )


def resolve_opencode_bin() -> str:
    """Resolve the OpenCode binary via OPENCODE_BIN, PATH, or standard Homebrew locations."""
    override = (os.environ.get("OPENCODE_BIN") or "").strip()
    if override:
        candidate = Path(override)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate.absolute())
        raise OpenCodeUltraError(f"OPENCODE_BIN is not an executable file: {override}")
    binary = shutil.which("opencode")
    if binary is not None:
        return str(Path(binary).absolute())
    for fallback in ("/opt/homebrew/bin/opencode", "/usr/local/bin/opencode"):
        candidate = Path(fallback)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate.absolute())
    raise OpenCodeUltraError("OpenCode CLI ('opencode') is not installed or not on PATH")


def _rates_for_model(model_id: str) -> tuple[float, float, float, float]:
    bare = model_id.strip().lower()
    if "/" in bare:
        bare = bare.split("/", 1)[1]
    if bare in MODEL_RATES_PER_1M:
        return MODEL_RATES_PER_1M[bare]
    for prefix, rates in MODEL_RATES_PER_1M.items():
        if bare.startswith(prefix):
            return rates
    return DEFAULT_FALLBACK_RATES


def _price_tokens(model_id: str, tokens: Mapping[str, Any]) -> float:
    def _num(val: object) -> int:
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
            return 0
        return max(0, int(val))

    cache = tokens.get("cache") if isinstance(tokens.get("cache"), Mapping) else {}
    inp = _num(tokens.get("input"))
    out = _num(tokens.get("output"))
    reasoning = _num(tokens.get("reasoning"))
    cache_read = _num(cache.get("read"))
    cache_write = _num(cache.get("write"))
    r_in, r_cr, r_cw, r_out = _rates_for_model(model_id)
    return (
        inp * r_in
        + cache_read * r_cr
        + cache_write * r_cw
        + (out + reasoning) * r_out
    ) / 1_000_000.0


def _validate_credential_value(value: object) -> dict[str, Any]:
    """Validate OpenCode v2.5.1 google-ai-plan OAuth + DPoP credential JSON."""
    if not isinstance(value, dict):
        raise OpenCodeUltraError("OpenCode credential value is not a JSON object")
    if value.get("type") != "oauth":
        raise OpenCodeUltraError("OpenCode google-ai-plan credential must have type 'oauth'")
    if value.get("methodID") != "google":
        raise OpenCodeUltraError("OpenCode google-ai-plan credential must have methodID 'google'")
    access = value.get("access")
    refresh = value.get("refresh")
    expires = value.get("expires")
    if not isinstance(access, str) or not access.strip():
        raise OpenCodeUltraError("OpenCode credential is missing an access token")
    if not isinstance(refresh, str) or not refresh.strip():
        raise OpenCodeUltraError("OpenCode credential is missing a refresh token")
    if isinstance(expires, bool) or not isinstance(expires, (int, float)) or not math.isfinite(expires):
        raise OpenCodeUltraError("OpenCode credential has an invalid expires timestamp")
    metadata = value.get("metadata")
    if not isinstance(metadata, dict):
        raise OpenCodeUltraError("OpenCode credential is missing metadata")
    email = metadata.get("email")
    if (
        not isinstance(email, str)
        or "@" not in email
        or any(ord(ch) < 32 for ch in email)
    ):
        raise OpenCodeUltraError("OpenCode credential is missing a valid email")
    normalized_email = email.strip().lower()
    if not normalized_email.endswith("@gmail.com"):
        raise OpenCodeUltraError(
            "Only personal @gmail.com Google AI Ultra accounts are supported (Workspace domains are rejected)"
        )
    sub = metadata.get("sub")
    if not isinstance(sub, str) or not sub.strip():
        raise OpenCodeUltraError("OpenCode credential is missing metadata.sub")
    dpop_key = metadata.get("dpopKey")
    if (
        not isinstance(dpop_key, dict)
        or not isinstance(dpop_key.get("x"), str) or not dpop_key["x"]
        or not isinstance(dpop_key.get("y"), str) or not dpop_key["y"]
        or not isinstance(dpop_key.get("d"), str) or not dpop_key["d"]
    ):
        raise OpenCodeUltraError("OpenCode credential is missing a valid ES256 dpopKey")
    return {
        "email": normalized_email,
        "sub": sub.strip(),
        "access": access,
        "refresh": refresh,
        "expires": expires,
        "dpopKey": dpop_key,
        "dpopNonce": metadata.get("dpopNonce"),
        "raw": value,
    }


def _dpop_public_coords(dpop_key: Mapping[str, Any]) -> tuple[str, str, str, str]:
    return (
        str(dpop_key.get("kty", "")),
        str(dpop_key.get("crv", "")),
        str(dpop_key.get("x", "")),
        str(dpop_key.get("y", "")),
    )


def _open_readonly_sqlite(db_path: Path) -> sqlite3.Connection:
    """Open an OpenCode SQLite DB strictly read-only with WAL support (never immutable=1)."""
    quoted = urllib.parse.quote(str(db_path), safe="/")
    conn = sqlite3.connect(f"file:{quoted}?mode=ro", uri=True, timeout=_DB_BUSY_READ_MS / 1000.0)
    conn.execute(f"PRAGMA busy_timeout = {_DB_BUSY_READ_MS}")
    return conn


def _read_google_credential_row(db_path: Path) -> dict[str, Any]:
    if not db_path.is_file() or db_path.is_symlink():
        raise OpenCodeUltraError("OpenCode credential database does not exist")
    try:
        conn = _open_readonly_sqlite(db_path)
    except sqlite3.Error as exc:
        raise OpenCodeUltraError(f"Cannot open OpenCode credential database: {exc}") from None
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(credential)").fetchall()}
        if not cols or "value" not in cols or "integration_id" not in cols:
            raise OpenCodeUltraError("OpenCode database has no credential table")
        sel_id = "id" if "id" in cols else "CAST(rowid AS TEXT) AS id"
        sel_label = "label" if "label" in cols else "'' AS label"
        sel_active = "active" if "active" in cols else "1 AS active"
        order = "active DESC, rowid DESC" if "active" in cols else "rowid DESC"
        row = conn.execute(
            f"SELECT {sel_id}, integration_id, {sel_label}, {sel_active}, value "
            f"FROM credential WHERE integration_id = ? ORDER BY {order} LIMIT 1",
            (INTEGRATION_ID,),
        ).fetchone()
    except sqlite3.Error as exc:
        raise OpenCodeUltraError(f"Cannot read OpenCode credential database: {exc}") from None
    finally:
        conn.close()
    if row is None:
        raise OpenCodeUltraError("No google-ai-plan credential found in OpenCode database")
    try:
        parsed_value = json.loads(row[4])
    except (TypeError, ValueError):
        raise OpenCodeUltraError("OpenCode google-ai-plan credential JSON is malformed") from None
    return {
        "id": row[0],
        "integrationID": row[1],
        "label": row[2] or "",
        "active": row[3],
        "value": parsed_value,
    }


def _extract_error_message(data: Mapping[str, Any]) -> str:
    err = data.get("error")
    if isinstance(err, str):
        return err
    if isinstance(err, Mapping):
        msg = err.get("message")
        if isinstance(msg, str) and msg:
            return msg
        nested = err.get("data")
        if isinstance(nested, Mapping) and isinstance(nested.get("message"), str):
            return nested["message"]
    return ""


def _extract_model_and_provider(data: Mapping[str, Any]) -> tuple[str, str]:
    model_ref = data.get("model") if isinstance(data.get("model"), Mapping) else {}
    provider_id = str(model_ref.get("providerID") or data.get("providerID") or "")
    model_id = str(model_ref.get("modelID") or model_ref.get("id") or data.get("modelID") or "")
    return provider_id, model_id


def _is_completed_turn(data: Mapping[str, Any]) -> bool:
    """True when an assistant turn has finished: a finish reason or a completion time.

    An in-progress turn has neither, and must not count as proof that Google accepted it.
    """
    if str(data.get("finish") or "").strip():
        return True
    t_obj = data.get("time") if isinstance(data.get("time"), Mapping) else {}
    return _epoch_s(t_obj.get("completed")) is not None


def _sidecar_row_is_final(row: Mapping[str, Any]) -> bool:
    data = row.get("data")
    if not isinstance(data, Mapping):
        return False
    return _is_completed_turn(data) or bool(_extract_error_message(data))


def _extract_message_ts_s(data: Mapping[str, Any], fallback_created: object) -> float | None:
    t_obj = data.get("time") if isinstance(data.get("time"), Mapping) else {}
    for candidate in (t_obj.get("completed"), t_obj.get("created"), fallback_created):
        ts = _epoch_s(candidate)
        if ts is not None:
            return ts
    return None


_FORBIDDEN_CONFIG_CONTENT_KEYS = frozenset({"plugin", "plugins", "provider", "providers"})


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Invalid JSON constant: {token}")


def _sanitize_config_content(val: str | None) -> str | None:
    """Return a clean JSON object string for OPENCODE_CONFIG_CONTENT, or None to omit it.

    Omits plugin and provider override keys, preserves safe unrelated settings,
    and drops empty or malformed content safely.
    """
    if val is None:
        return None
    stripped = val.strip()
    if not stripped:
        return None
    try:
        parsed = json.loads(stripped, parse_constant=_reject_json_constant)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    cleaned = {
        k: v
        for k, v in parsed.items()
        if not isinstance(k, str) or k.lower() not in _FORBIDDEN_CONFIG_CONTENT_KEYS
    }
    if not cleaned:
        return None
    return json.dumps(cleaned, separators=(",", ":"))


def build_isolated_env(
    xdg_root: Path,
    base_env: Mapping[str, str] | None = None,
    *,
    strip_all_config_content: bool = False,
) -> dict[str, str]:
    """Build isolated OpenCode XDG + containment env, preserving the client's server credentials."""
    env = dict(os.environ if base_env is None else base_env)
    env.pop("OPENCODE_CONFIG", None)
    if strip_all_config_content:
        env.pop("OPENCODE_CONFIG_CONTENT", None)
    else:
        sanitized = _sanitize_config_content(env.get("OPENCODE_CONFIG_CONTENT"))
        if sanitized is None:
            env.pop("OPENCODE_CONFIG_CONTENT", None)
        else:
            env["OPENCODE_CONFIG_CONTENT"] = sanitized
    env.update(
        {
            "XDG_DATA_HOME": str(xdg_root / "data"),
            "XDG_CONFIG_HOME": str(xdg_root / "config"),
            "XDG_CACHE_HOME": str(xdg_root / "cache"),
            "XDG_STATE_HOME": str(xdg_root / "state"),
            "OPENCODE_CONFIG_DIR": str(xdg_root / "config" / "opencode"),
            **ISOLATED_OPENCODE_FLAGS,
        }
    )
    return env


class OpenCodeUltraAccountSwitcher:
    """Isolated multi-account Google AI Ultra provider for OpenCode v2.5.1."""

    def __init__(
        self,
        debug: bool = False,
        *,
        notifier: EventNotifier | None = None,
        credit_prober: Any = None,
    ) -> None:
        del debug
        self._injected_notifier = notifier
        self._cached_notifier: EventNotifier | None = None
        self._migrated_backup_root: Path | None = None
        self._credit_prober = credit_prober
        self._credit_keys: Any = None

    @property
    def credit_keys(self):
        """Gemini API prepaid credit keys: the fallback pool behind the Ultra slots."""
        if self._credit_keys is None:
            from ccswap.gemini_credits import GeminiCreditKeys

            self._credit_keys = GeminiCreditKeys(self, prober=self._credit_prober)
        return self._credit_keys

    def _credit_rows(self) -> tuple[list[dict[str, Any]], str | None]:
        try:
            return self.credit_keys.list_status(), None
        except ClaudeSwitchError as exc:
            return [], str(exc)
        except (OSError, ValueError) as exc:
            return [], f"credit keys unreadable: {type(exc).__name__}"

    def _credit_key_for(self, identifier: str, data: Mapping[str, Any] | None = None) -> str | None:
        """Resolve ``key:<id>`` or a credit key's display number (101+), unless it names an Ultra slot."""
        ident = str(identifier).strip()
        if data is not None and ident in data.get("accounts", {}):
            return None
        if not (ident.lower().startswith("key:") or (ident.isdigit() and int(ident) >= 100)):
            return None
        try:
            return self.credit_keys.resolve(ident)
        except ClaudeSwitchError:
            return None

    @property
    def backup_dir(self) -> Path:
        return paths.get_backup_root() / PROVIDER_ID

    @property
    def sequence_file(self) -> Path:
        return self.backup_dir / "accounts.json"

    @property
    def lock_file(self) -> Path:
        return self.backup_dir / ".lock"

    @property
    def accounts_dir(self) -> Path:
        return self.backup_dir / "accounts"

    @property
    def locks_dir(self) -> Path:
        return self.backup_dir / "locks"

    @property
    def staging_dir(self) -> Path:
        return self.backup_dir / "staging"

    def live_lock_path(self, number: str) -> Path:
        return self.locks_dir / f"live-{number}.lock"

    def account_lock_path(self, number: str) -> Path:
        return self.locks_dir / f"acct-{number}.lock"

    def usage_state_path(self, number: str) -> Path:
        return self.backup_dir / f"usage-{number}.json"

    def sidecar_usage_path(self, number: str) -> Path:
        return self.backup_dir / f"usage-sidecar-{number}.jsonl"

    @property
    def sticky_file(self) -> Path:
        return self.backup_dir / "sticky.json"

    def _ensure_legacy_backup_migrated(self, target_path: Path) -> None:
        backup_root = paths.get_backup_root()
        if self._migrated_backup_root == backup_root:
            return
        try:
            abs_target = target_path.resolve()
            abs_root = backup_root.resolve()
        except OSError:
            abs_target = Path(os.path.abspath(str(target_path)))
            abs_root = Path(os.path.abspath(str(backup_root)))
        if abs_target != abs_root and abs_root not in abs_target.parents:
            return
        _refuse_real_home_write(backup_root)
        if paths.migrate_legacy_backup_dir(backup_root):
            legacy = paths.get_legacy_backup_root()
            print(
                f"ccswap: migrated data from {legacy} to {backup_root}",
                file=sys.stderr,
            )
        self._migrated_backup_root = backup_root

    def _ensure_private_dir(self, path: Path) -> None:
        _refuse_real_home_write(path)
        self._ensure_legacy_backup_migrated(path)
        missing = []
        current = path
        while not current.exists():
            missing.append(current)
            current = current.parent
        for directory in reversed(missing):
            directory.mkdir(mode=0o700)
        if path.is_symlink() or not path.is_dir():
            raise OpenCodeUltraError(f"OpenCode Ultra storage directory is unsafe: {path}")
        path.chmod(0o700)

    def _write_text(self, path: Path, text: str) -> None:
        _refuse_real_home_write(path)
        self._ensure_private_dir(path.parent)
        try:
            atomic_write_text(path, text, mode=0o600, follow_symlinks=False)
        except OSError as exc:
            raise OpenCodeUltraError(f"Cannot save OpenCode Ultra data: {exc}") from None

    def _write_json(self, path: Path, document: dict[str, Any]) -> None:
        encoded = json.dumps(document, ensure_ascii=True, indent=2, sort_keys=True) + "\n"
        self._write_text(path, encoded)

    @staticmethod
    def _read_json(path: Path) -> dict[str, Any]:
        try:
            if path.is_symlink():
                raise ValueError("symlink")
            doc = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(doc, dict):
                raise ValueError("not an object")
            return doc
        except (OSError, ValueError, UnicodeError):
            raise OpenCodeUltraError(f"Cannot read valid OpenCode Ultra JSON: {path.name}") from None

    def _lock(self) -> FileLock:
        self._ensure_private_dir(self.backup_dir)
        if self.lock_file.is_symlink():
            raise OpenCodeUltraError("OpenCode Ultra lock path is unsafe")
        _refuse_real_home_write(self.lock_file)
        fd = os.open(self.lock_file, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        self.lock_file.chmod(0o600)
        return FileLock(self.lock_file, timeout=_LOCK_TIMEOUT_S)

    def _account_lock(self, number: str) -> FileLock:
        self._ensure_private_dir(self.locks_dir)
        lock_path = self.account_lock_path(number)
        if lock_path.is_symlink():
            raise OpenCodeUltraError("OpenCode Ultra account lock path is unsafe")
        _refuse_real_home_write(lock_path)
        fd = os.open(lock_path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        lock_path.chmod(0o600)
        return FileLock(lock_path, timeout=_LOCK_TIMEOUT_S)

    @contextlib.contextmanager
    def _slot_write_guard(self, identifier: str):
        """Resolve a slot and lock it for a state write, in the same order remove uses.

        Holding the roster lock until the account lock is taken means a concurrent remove
        cannot delete the slot between resolution and the write, so a write never recreates
        state or sidecar files for an account that is gone.
        """
        with self._lock():
            data = self._roster()
            number = self._resolve(identifier, data)
            with self._account_lock(number):
                yield number, data

    def is_live_locked(self, number: str) -> bool:
        """Non-blocking probe: True when a live server holds LOCK_SH on live-<num>.lock."""
        lock_path = self.live_lock_path(number)
        if fcntl is None or not lock_path.exists() or lock_path.is_symlink():
            return False
        try:
            fd = os.open(lock_path, os.O_RDWR)
        except OSError:
            try:
                fd = os.open(lock_path, os.O_RDONLY)
            except OSError:
                return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        except (BlockingIOError, OSError) as exc:
            if isinstance(exc, BlockingIOError) or exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                return True
            return False
        finally:
            os.close(fd)

    @contextlib.contextmanager
    def _exclusive_live_guard(self, number: str, action: str):
        """Acquire non-blocking LOCK_EX on live-<num>.lock; refuse cleanly if a live server holds LOCK_SH."""
        _require_posix(action)
        self._ensure_private_dir(self.locks_dir)
        lock_path = self.live_lock_path(number)
        if lock_path.is_symlink():
            raise OpenCodeUltraError("OpenCode Ultra live lock path is unsafe")
        _refuse_real_home_write(lock_path)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            os.fchmod(fd, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (BlockingIOError, OSError) as exc:
                if isinstance(exc, BlockingIOError) or exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    raise OpenCodeUltraError(
                        f"Account {number} has an active live session; refusing to {action}"
                    ) from None
                raise OpenCodeUltraError(f"Cannot lock live session guard for account {number}: {exc}") from None
            try:
                yield
            finally:
                with contextlib.suppress(OSError):
                    fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def _roster(self) -> dict[str, Any]:
        if not self.sequence_file.exists() and not self.sequence_file.is_symlink():
            return {"version": 1, "accounts": {}}
        data = self._read_json(self.sequence_file)
        accounts = data.get("accounts")
        if type(data.get("version")) is not int or data["version"] != 1 or not isinstance(accounts, dict):
            raise OpenCodeUltraError("Invalid OpenCode Ultra account roster")
        emails: set[str] = set()
        subs: set[str] = set()
        for number, acct in accounts.items():
            if (
                not isinstance(number, str)
                or not number.isascii()
                or not number.isdigit()
                or str(int(number)) != number
                or int(number) < 1
                or not isinstance(acct, dict)
                or not isinstance(acct.get("email"), str)
                or not acct["email"].endswith("@gmail.com")
                or not isinstance(acct.get("sub"), str)
                or not acct["sub"]
                or acct["email"] in emails
                or acct["sub"] in subs
            ):
                raise OpenCodeUltraError("Invalid OpenCode Ultra account roster")
            emails.add(acct["email"])
            subs.add(acct["sub"])
        return data

    def _resolve(self, identifier: str, data: dict[str, Any]) -> str:
        accounts = data["accounts"]
        if identifier in accounts:
            return identifier
        lowered = identifier.strip().lower()
        matches = [
            num
            for num, acct in accounts.items()
            if acct["email"].lower() == lowered or acct.get("slug", "").lower() == lowered
        ]
        if len(matches) != 1:
            raise OpenCodeUltraError(f"No unique OpenCode Ultra account matches {identifier!r}")
        return matches[0]

    def account_xdg_dir(self, number: str, data: dict[str, Any] | None = None) -> Path:
        roster = data if data is not None else self._roster()
        acct = roster["accounts"].get(number)
        if not isinstance(acct, dict):
            raise OpenCodeUltraError(f"OpenCode Ultra account {number} not found")
        xdg_rel = acct.get("xdgDir")
        if isinstance(xdg_rel, str) and xdg_rel:
            rel = Path(xdg_rel)
        else:
            rel = Path("accounts") / f"{number}-{acct.get('slug') or _slug_from_email(acct['email'])}"
        # The roster is data: confine every slot to accounts/<number>-<slug> so a malformed
        # entry can never point reads, writes or remove_account's rmtree at another slot or
        # outside the backup tree.
        if (
            rel.is_absolute()
            or len(rel.parts) != 2
            or rel.parts[0] != "accounts"
            or rel.parts[1] in (".", "..")
            or not rel.parts[1].startswith(f"{number}-")
        ):
            raise OpenCodeUltraError(f"OpenCode Ultra account {number} has an unsafe directory in the roster")
        return self.backup_dir / rel

    def account_db_path(self, number: str, data: dict[str, Any] | None = None) -> Path:
        return self.account_xdg_dir(number, data) / "data" / "opencode" / "opencode.db"

    def _init_xdg_skeleton(self, root: Path) -> None:
        self._ensure_private_dir(root)
        for rel in ("data/opencode", "config/opencode", "cache", "state"):
            self._ensure_private_dir(root / rel)
        self._write_json(root / "config" / "opencode" / "opencode.json", CLEAN_OPENCODE_CONFIG)

    def _get_notifier(self) -> EventNotifier | None:
        if self._injected_notifier is not None:
            return self._injected_notifier
        if self._cached_notifier is None:
            self._cached_notifier = EventNotifier.for_engine(
                paths.get_backup_root(), PROVIDER_ID, dry_run=False
            )
        return self._cached_notifier

    def _notify_402(
        self,
        slot: str,
        email: str,
        sub: str,
        resets_at: str | None,
        learned_cap_usd: float | None,
    ) -> None:
        notifier = self._get_notifier()
        if notifier is None:
            return
        event = OpenCodeUltraExhaustedEvent(
            slot=slot,
            email=email,
            sub_hash=_sub_hash(sub),
            resets_at=resets_at,
            learned_cap_usd=learned_cap_usd,
        )
        notifier.handle(event)

    def _read_usage_state(self, number: str) -> dict[str, Any]:
        path = self.usage_state_path(number)
        if not path.exists() and not path.is_symlink():
            return {}
        return self._read_json(path)

    def _read_usage_state_safe(self, number: str) -> tuple[dict[str, Any], str | None]:
        try:
            return self._read_usage_state(number), None
        except OpenCodeUltraError as exc:
            return {}, str(exc)

    def _write_usage_state(self, number: str, state: dict[str, Any]) -> None:
        # Defense in depth: never persist raw credential secrets into usage state.
        sanitized = {
            k: v
            for k, v in state.items()
            if k not in ("access", "refresh", "dpopKey", "dpopNonce", "token", "value")
        }
        self._write_json(self.usage_state_path(number), sanitized)

    # ------------------------------------------------------------------
    # Enrollment and re-auth
    # ------------------------------------------------------------------

    def _run_canary(self, opencode_bin: str, staging_root: Path, env: dict[str, str]) -> dict[str, Any]:
        """Run isolated zero-Antigravity-burn canary against google-ai-plan/gemini-3.5-flash-lite."""
        cmd = [
            opencode_bin,
            "run",
            "--standalone",
            "--archived",
            "--format",
            "json",
            "--model",
            CANARY_MODEL,
            "--",
            "Reply OK",
        ]
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(staging_root),
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=_CANARY_TIMEOUT_S,
            )
        except subprocess.TimeoutExpired:
            raise OpenCodeUltraError("OpenCode Ultra enrollment canary timed out") from None
        except OSError as exc:
            raise OpenCodeUltraError(f"Failed to run OpenCode Ultra canary: {exc}") from None

        combined_output = f"{proc.stdout or ''}\n{proc.stderr or ''}"
        db_path = staging_root / "data" / "opencode" / "opencode.db"
        scan = self._scan_db_messages(db_path, since_s=0.0) if db_path.is_file() else {
            "latest_success_ts": None,
            "latest_402": None,
            "latest_ineligible": None,
        }

        if scan["latest_ineligible"] is not None or _INELIGIBLE_RE.search(combined_output):
            raise OpenCodeUltraError(
                "Account doesn't have an eligible Google AI Ultra plan; enrollment rejected"
            )

        if scan["latest_402"] is not None:
            err_ts, resets_at_iso, err_msg, _estimated = scan["latest_402"]
            return {
                "exhausted": True,
                "exhaustedAt": _iso_utc_ms(err_ts),
                "resetsAt": resets_at_iso,
                "message": err_msg,
            }

        if _ALLOWANCE_402_RE.search(combined_output):
            now = time.time()
            delta_s = parse_reset_countdown_seconds(combined_output)
            resets_at_iso = iso_utc(now + delta_s) if delta_s is not None else None
            return {
                "exhausted": True,
                "exhaustedAt": _iso_utc_ms(now),
                "resetsAt": resets_at_iso,
                "message": combined_output.strip()[:300],
            }

        if proc.returncode != 0:
            raise OpenCodeUltraError(
                f"OpenCode Ultra enrollment canary failed (exit {proc.returncode})"
            )

        if scan["latest_success_ts"] is None:
            raise OpenCodeUltraError(
                "OpenCode Ultra enrollment canary did not record a google-ai-plan assistant response"
            )

        return {"exhausted": False, "exhaustedAt": None, "resetsAt": None, "message": None}

    def login(self, *, reauth: str | None = None) -> dict[str, Any]:
        """Enroll a new personal @gmail.com Google AI Ultra account, or re-authenticate an existing slot."""
        _require_posix("enroll an account")
        opencode_bin = resolve_opencode_bin()

        existing_slot: str | None = None
        existing_sub: str | None = None
        if reauth is not None:
            data = self._roster()
            existing_slot = self._resolve(reauth, data)
            existing_sub = data["accounts"][existing_slot]["sub"]
            if self.is_live_locked(existing_slot):
                raise OpenCodeUltraError(
                    f"Account {existing_slot} has an active live session; stop it before --reauth"
                )

        self._ensure_private_dir(self.staging_dir)
        stage_root = self.staging_dir / f"stage-{uuid.uuid4().hex}"
        promoted = False
        try:
            self._init_xdg_skeleton(stage_root)
            stage_env = build_isolated_env(stage_root, strip_all_config_content=True)

            login_proc = subprocess.run(
                [opencode_bin, "--standalone", "auth", "login", INTEGRATION_ID],
                cwd=str(stage_root),
                env=stage_env,
            )
            if login_proc.returncode != 0:
                raise OpenCodeUltraError(
                    f"OpenCode authentication did not complete (exit {login_proc.returncode})"
                )

            stage_db = stage_root / "data" / "opencode" / "opencode.db"
            cred_row = _read_google_credential_row(stage_db)
            validated = _validate_credential_value(cred_row["value"])

            if existing_slot is not None:
                if validated["sub"] != existing_sub:
                    raise OpenCodeUltraError(
                        f"Re-authenticated Google account does not match slot {existing_slot}"
                    )
                with self._lock():
                    data = self._roster()
                    if existing_slot not in data["accounts"]:
                        raise OpenCodeUltraError(f"OpenCode Ultra account {existing_slot} no longer exists")
                    # The login ran outside the lock; the slot number may now belong to someone else.
                    if data["accounts"][existing_slot].get("sub") != existing_sub:
                        raise OpenCodeUltraError(
                            f"OpenCode Ultra account {existing_slot} changed during re-authentication"
                        )
                    with self._account_lock(existing_slot), self._exclusive_live_guard(
                        existing_slot, "re-authenticate"
                    ):
                        canon_db = self.account_db_path(existing_slot, data)
                        self._replace_credential_row(canon_db, cred_row)
                        # Clear any refresh_conflict marker on successful re-auth.
                        state = self._read_usage_state(existing_slot)
                        if state.get("refreshConflict"):
                            state.pop("refreshConflict", None)
                            self._write_usage_state(existing_slot, state)
                return {
                    "number": int(existing_slot),
                    "email": validated["email"],
                    "reauthenticated": True,
                }

            # Fresh enrollment: reject duplicates before running canary.
            with self._lock():
                pre_data = self._roster()
                for num, acct in pre_data["accounts"].items():
                    if acct["sub"] == validated["sub"] or acct["email"] == validated["email"]:
                        raise OpenCodeUltraError(
                            f"Google account {validated['email']} is already enrolled in slot {num}"
                        )

            canary = self._run_canary(opencode_bin, stage_root, stage_env)

            with self._lock():
                data = self._roster()
                for num, acct in data["accounts"].items():
                    if acct["sub"] == validated["sub"] or acct["email"] == validated["email"]:
                        raise OpenCodeUltraError(
                            f"Google account {validated['email']} is already enrolled in slot {num}"
                        )
                slot_num = str(max(map(int, data["accounts"]), default=0) + 1)
                slug = _slug_from_email(validated["email"])
                rel_xdg = f"accounts/{slot_num}-{slug}"
                target_root = self.backup_dir / rel_xdg
                self._ensure_private_dir(self.accounts_dir)
                if target_root.exists():
                    raise OpenCodeUltraError(f"Target account directory already exists: {target_root}")
                os.replace(stage_root, target_root)
                promoted = True
                roster_committed = False
                try:
                    # Ensure permissions on promoted root, database, and clean config.
                    self._ensure_private_dir(target_root)
                    for rel in ("data", "data/opencode", "config", "config/opencode", "cache", "state"):
                        self._ensure_private_dir(target_root / rel)
                    for db_file in (
                        target_root / "data" / "opencode" / "opencode.db",
                        target_root / "data" / "opencode" / "opencode.db-wal",
                        target_root / "data" / "opencode" / "opencode.db-shm",
                    ):
                        if db_file.exists() and not db_file.is_symlink():
                            db_file.chmod(0o600)
                    self._write_json(
                        target_root / "config" / "opencode" / "opencode.json",
                        CLEAN_OPENCODE_CONFIG,
                    )
                    data["accounts"][slot_num] = {
                        "email": validated["email"],
                        "sub": validated["sub"],
                        "slug": slug,
                        "xdgDir": rel_xdg,
                        "added": iso_utc(time.time()),
                        "active": False,
                        "disabled": False,
                        "standby": False,
                    }
                    self._write_json(self.sequence_file, data)
                    roster_committed = True
                finally:
                    # Without a roster entry the promoted directory is an orphan that would
                    # block this slot number forever ("Target account directory already exists").
                    if not roster_committed and target_root.exists() and not target_root.is_symlink():
                        shutil.rmtree(target_root, ignore_errors=True)
                if canary["exhausted"]:
                    state = {
                        "exhaustedAt": canary["exhaustedAt"],
                        "resetsAt": canary["resetsAt"],
                        "exhaustedMessage": canary["message"],
                        "learnedCapUsd": 0.0,
                    }
                    self._write_usage_state(slot_num, state)

            return {
                "number": int(slot_num),
                "email": validated["email"],
                "exhausted": bool(canary["exhausted"]),
                "resetsAt": canary["resetsAt"],
            }
        finally:
            if not promoted and stage_root.exists():
                shutil.rmtree(stage_root, ignore_errors=True)

    def _replace_credential_row(self, db_path: Path, cred_row: Mapping[str, Any]) -> None:
        _refuse_real_home_write(db_path)
        if not db_path.is_file() or db_path.is_symlink():
            raise OpenCodeUltraError("Canonical OpenCode database is missing")
        encoded_val = json.dumps(cred_row["value"], ensure_ascii=True, separators=(",", ":"))
        now_ms = int(time.time() * 1000)
        conn = sqlite3.connect(str(db_path), timeout=_DB_BUSY_WRITE_MS / 1000.0, isolation_level=None)
        try:
            conn.execute(f"PRAGMA busy_timeout = {_DB_BUSY_WRITE_MS}")
            conn.execute("BEGIN IMMEDIATE")
            cols = {row[1] for row in conn.execute("PRAGMA table_info(credential)").fetchall()}
            order_clause = "ORDER BY active DESC, rowid DESC" if "active" in cols else "ORDER BY rowid DESC"
            existing = conn.execute(
                f"SELECT rowid FROM credential WHERE integration_id = ? {order_clause} LIMIT 1",
                (INTEGRATION_ID,),
            ).fetchone()
            if existing is not None:
                if "time_updated" in cols:
                    conn.execute(
                        "UPDATE credential SET value = ?, time_updated = ? WHERE rowid = ?",
                        (encoded_val, now_ms, existing[0]),
                    )
                else:
                    conn.execute(
                        "UPDATE credential SET value = ? WHERE rowid = ?",
                        (encoded_val, existing[0]),
                    )
            else:
                insert_cols = ["id", "integration_id", "value"]
                insert_vals: list[Any] = [cred_row.get("id") or f"cred-{uuid.uuid4().hex[:8]}", INTEGRATION_ID, encoded_val]
                if "label" in cols:
                    insert_cols.append("label")
                    insert_vals.append(cred_row.get("label") or "")
                if "active" in cols:
                    insert_cols.append("active")
                    insert_vals.append(1)
                if "time_created" in cols:
                    insert_cols.append("time_created")
                    insert_vals.append(now_ms)
                if "time_updated" in cols:
                    insert_cols.append("time_updated")
                    insert_vals.append(now_ms)
                placeholders = ", ".join("?" for _ in insert_cols)
                conn.execute(
                    f"INSERT INTO credential ({', '.join(insert_cols)}) VALUES ({placeholders})",
                    insert_vals,
                )
            conn.execute("COMMIT")
        except sqlite3.Error as exc:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
            raise OpenCodeUltraError(f"Cannot update OpenCode credential database: {exc}") from None
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Read-only spend & 402 scanner + sidecar usage ledger
    # ------------------------------------------------------------------

    def _scan_db_messages(
        self,
        db_path: Path,
        *,
        since_s: float,
        provider_ids: tuple[str, ...] = (INTEGRATION_ID,),
    ) -> dict[str, Any]:
        """Read-only WAL-safe scan of session_message rows for google-ai-plan.

        ``provider_ids`` lets the Gemini API credit-key runner reuse this
        harvester for its own isolated database (provider ``gemini-credits``).
        """
        messages: dict[str, dict[str, Any]] = {}
        # Ids of fork copies dropped in favor of their origin, so a sidecar copy of the same
        # row is not counted as a new message either.
        fork_copy_ids: set[str] = set()
        latest_success_ts: float | None = None
        latest_402: tuple[float, str | None, str] | None = None
        latest_ineligible: tuple[float, str] | None = None
        latest_error: tuple[float, str] | None = None
        # Every error row, so a caller can find the newest error that matters to it
        # even when an unrelated error (a timeout, say) came after it.
        errors: list[tuple[float, str]] = []

        def _empty(scan_error: str | None = None) -> dict[str, Any]:
            return {
                "messages": messages,
                "fork_copy_ids": fork_copy_ids,
                "latest_success_ts": latest_success_ts,
                "latest_402": latest_402,
                "latest_ineligible": latest_ineligible,
                "scan_error": scan_error,
                "scan_failed": scan_error is not None,
                "latest_error": latest_error,
                "errors": errors,
            }

        if not db_path.is_file() or db_path.is_symlink():
            return _empty()

        since_ms = int(since_s * 1000)
        try:
            conn = _open_readonly_sqlite(db_path)
        except sqlite3.Error:
            return _empty("cannot read the OpenCode database")
        try:
            tables = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
            }
            if "session_message" not in tables:
                # A database without the message table is not an empty history: spend is unknown.
                return _empty("the OpenCode database has no session_message table")
            msg_cols = {row[1] for row in conn.execute("PRAGMA table_info(session_message)").fetchall()}
            has_seq = "seq" in msg_cols
            has_session_id = "session_id" in msg_cols
            has_time_created = "time_created" in msg_cols

            # Resolve session_v2 fork lineage if available.
            forks: dict[str, tuple[str, int, float]] = {}
            if "session_v2" in tables and has_seq and has_session_id:
                sv2_cols = {row[1] for row in conn.execute("PRAGMA table_info(session_v2)").fetchall()}
                if {"id", "fork_session_id", "fork_boundary", "time_created"} <= sv2_cols:
                    fork_rows = conn.execute(
                        """
                        SELECT fork.id, fork.fork_session_id, fork.time_created,
                          (SELECT MAX(copied.seq) FROM session_message AS copied
                           WHERE copied.session_id = fork.fork_session_id
                             AND CASE json_extract(fork.fork_boundary, '$.type')
                               WHEN 'through' THEN copied.seq <= boundary.seq
                               WHEN 'before' THEN copied.seq < boundary.seq
                             END) AS last_copied_seq
                        FROM session_v2 AS fork
                        JOIN session_message AS boundary
                          ON boundary.session_id = fork.fork_session_id
                         AND boundary.id = json_extract(fork.fork_boundary, '$.messageID')
                        WHERE fork.fork_session_id IS NOT NULL AND json_valid(fork.fork_boundary)
                        """
                    ).fetchall()
                    for fid, parent, fcreated, last_seq in fork_rows:
                        if isinstance(last_seq, int) and isinstance(fcreated, (int, float)):
                            forks[str(fid)] = (str(parent), last_seq, _epoch_s(fcreated) or 0.0)

            def _origin_key(session_id: str, seq: int | None, created_s: float) -> str | None:
                if seq is None or not session_id or not forks:
                    return None
                visited: set[str] = set()
                cur = session_id
                while cur in forks and cur not in visited:
                    parent, last_seq, fork_created_s = forks[cur]
                    if seq <= last_seq and created_s < fork_created_s:
                        visited.add(cur)
                        cur = parent
                    else:
                        break
                return f"{cur}:{seq}"

            sel_session = "session_id" if has_session_id else "''"
            sel_seq = "seq" if has_seq else "NULL"
            sel_created = "time_created" if has_time_created else "NULL"
            where = ["type = 'assistant'"]
            params: list[Any] = []
            if has_time_created and since_ms > 0:
                where.append("time_created >= ?")
                params.append(since_ms)

            rows = conn.execute(
                f"SELECT id, {sel_session}, {sel_seq}, {sel_created}, data "
                f"FROM session_message WHERE {' AND '.join(where)} ORDER BY rowid ASC",
                params,
            ).fetchall()
        except sqlite3.Error:
            return _empty("cannot read the OpenCode database")
        finally:
            conn.close()

        seen_origins: set[str] = set()
        for msg_id, session_id, seq, created_raw, raw_data in rows:
            if not isinstance(raw_data, str):
                continue
            try:
                data = json.loads(raw_data)
            except ValueError:
                continue
            if not isinstance(data, dict):
                continue
            provider_id, model_id = _extract_model_and_provider(data)
            if provider_id not in provider_ids:
                continue
            ts_s = _extract_message_ts_s(data, created_raw)
            if ts_s is None or ts_s < since_s:
                continue

            origin = _origin_key(str(session_id or ""), seq if isinstance(seq, int) else None, ts_s)
            if origin is not None:
                if origin in seen_origins:
                    if msg_id is not None:
                        fork_copy_ids.add(str(msg_id))
                    continue
                seen_origins.add(origin)

            finish = str(data.get("finish") or "").lower()
            err_msg = _extract_error_message(data)
            is_error = finish == "error" or bool(err_msg)
            if is_error:
                if latest_error is None or ts_s > latest_error[0]:
                    latest_error = (ts_s, err_msg)
                errors.append((ts_s, err_msg))
                if _INELIGIBLE_RE.search(err_msg):
                    if latest_ineligible is None or ts_s > latest_ineligible[0]:
                        latest_ineligible = (ts_s, err_msg)
                elif _ALLOWANCE_402_RE.search(err_msg):
                    if latest_402 is None or ts_s > latest_402[0]:
                        latest_402 = _allowance_402(ts_s, err_msg)
            elif _is_completed_turn(data):
                if latest_success_ts is None or ts_s > latest_success_ts:
                    latest_success_ts = ts_s

            mid = str(msg_id or data.get("id") or f"row-{len(messages)}")
            if mid not in messages:
                messages[mid] = {
                    "id": mid,
                    "model": model_id,
                    "tokens": data.get("tokens") if isinstance(data.get("tokens"), dict) else {},
                    "ts_s": ts_s,
                    "is_error": is_error,
                    "final": is_error or _is_completed_turn(data),
                }

        return {
            "messages": messages,
            "fork_copy_ids": fork_copy_ids,
            "latest_success_ts": latest_success_ts,
            "latest_402": latest_402,
            "latest_ineligible": latest_ineligible,
            "scan_error": None,
            "scan_failed": False,
            "latest_error": latest_error,
            "errors": errors,
        }

    def _read_sidecar_usage_rows(self, number: str) -> list[dict[str, Any]]:
        """Read the slot's sidecar rows. A missing sidecar is empty; an unreadable one raises."""
        path = self.sidecar_usage_path(number)
        if path.is_symlink():
            raise OpenCodeUltraError(f"OpenCode Ultra usage sidecar for account {number} is unsafe")
        if not path.exists():
            return []
        out: list[dict[str, Any]] = []
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    out.append(row)
        except (OSError, UnicodeError):
            raise OpenCodeUltraError(f"Cannot read the OpenCode Ultra usage sidecar for account {number}") from None
        return out

    def record_usage(self, identifier: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
        """Atomically merge externally captured session_message rows into usage-sidecar-<slot>.jsonl deduped by id."""
        if isinstance(rows, dict):
            rows = [rows]
        if not isinstance(rows, list):
            raise OpenCodeUltraError("record-usage expects a JSON array of session_message rows")

        with self._slot_write_guard(identifier) as (number, _data):
            existing = self._read_sidecar_usage_rows(number)
            index = {r["id"]: i for i, r in enumerate(existing) if isinstance(r.get("id"), str) and r.get("id")}
            added = 0
            updated = 0
            for raw in rows:
                if not isinstance(raw, dict):
                    continue
                msg_id = raw.get("id")
                if not isinstance(msg_id, str) or not msg_id.strip():
                    continue
                raw_data = raw.get("data")
                if isinstance(raw_data, str):
                    try:
                        parsed_data = json.loads(raw_data)
                    except ValueError:
                        parsed_data = {}
                else:
                    parsed_data = raw_data
                if not isinstance(parsed_data, dict):
                    parsed_data = {}
                clean_data: dict[str, Any] = {}
                # Normalize with the same extractors the scanner uses, so a row that counts
                # in SQLite (top-level providerID/modelID, error.data.message) counts here too.
                provider_id, model_id = _extract_model_and_provider(parsed_data)
                if provider_id or model_id:
                    clean_data["model"] = {"providerID": provider_id, "modelID": model_id}
                for keep_key in ("tokens", "time", "finish", "role"):
                    if keep_key in parsed_data:
                        clean_data[keep_key] = parsed_data[keep_key]
                err_msg = _extract_error_message(parsed_data)
                err_obj = parsed_data.get("error")
                if err_msg or isinstance(err_obj, Mapping):
                    clean_err: dict[str, Any] = {}
                    if isinstance(err_obj, Mapping) and isinstance(err_obj.get("type"), str):
                        clean_err["type"] = err_obj["type"]
                    if err_msg:
                        clean_err["message"] = err_msg
                    if clean_err:
                        clean_data["error"] = clean_err
                sanitized = {
                    "id": msg_id,
                    "session_id": str(raw.get("session_id") or ""),
                    "type": str(raw.get("type") or "assistant"),
                    "time_created": raw.get("time_created"),
                    "data": clean_data,
                }
                pos = index.get(msg_id)
                if pos is None:
                    index[msg_id] = len(existing)
                    existing.append(sanitized)
                    added += 1
                elif existing[pos] != sanitized and not (
                    _sidecar_row_is_final(existing[pos]) and not _sidecar_row_is_final(sanitized)
                ):
                    # A later copy of the same message (final tokens, or the error it ended
                    # with) replaces the partial one. A final row is never downgraded.
                    existing[pos] = sanitized
                    updated += 1
            text = "".join(
                json.dumps(item, ensure_ascii=True, separators=(",", ":")) + "\n"
                for item in existing
            )
            self._write_text(self.sidecar_usage_path(number), text)
            return {"slot": int(number), "added": added, "updated": updated, "total": len(existing)}

    def _scan_account_usage(
        self,
        number: str,
        acct: Mapping[str, Any],
        *,
        now: float | None = None,
        persist_updates: bool = True,
        roster_locked: bool = False,
    ) -> dict[str, Any]:
        """Scan one slot's 30-day usage and, with ``persist_updates``, save state transitions.

        Pass ``roster_locked=True`` only when the caller already holds the roster lock.
        """
        now = time.time() if now is None else now
        since_s = now - WINDOW_30D_S
        db_path = self.account_db_path(number, {"accounts": {number: dict(acct)}})
        scan = self._scan_db_messages(db_path, since_s=since_s)
        messages: dict[str, dict[str, Any]] = dict(scan["messages"])
        fork_copy_ids: set[str] = scan.get("fork_copy_ids") or set()
        latest_success_ts: float | None = scan["latest_success_ts"]
        latest_402 = scan["latest_402"]
        latest_ineligible = scan["latest_ineligible"]

        # Merge sidecar rows, deduplicating by session_message.id.
        sidecar_error: str | None = None
        try:
            sidecar_rows = self._read_sidecar_usage_rows(number)
        except OpenCodeUltraError as exc:
            sidecar_rows = []
            sidecar_error = str(exc)
        for row in sidecar_rows:
            mid = row.get("id")
            if not isinstance(mid, str) or not mid or mid in fork_copy_ids:
                continue
            if str(row.get("type") or "assistant") != "assistant":
                continue
            raw_data = row.get("data")
            if isinstance(raw_data, str):
                try:
                    data = json.loads(raw_data)
                except ValueError:
                    continue
            elif isinstance(raw_data, dict):
                data = raw_data
            else:
                continue
            if not isinstance(data, dict):
                continue
            provider_id, model_id = _extract_model_and_provider(data)
            if provider_id != INTEGRATION_ID:
                continue
            ts_s = _extract_message_ts_s(data, row.get("time_created"))
            if ts_s is None or ts_s < since_s:
                continue
            finish = str(data.get("finish") or "").lower()
            err_msg = _extract_error_message(data)
            is_error = finish == "error" or bool(err_msg)
            if is_error:
                if _INELIGIBLE_RE.search(err_msg):
                    if latest_ineligible is None or ts_s > latest_ineligible[0]:
                        latest_ineligible = (ts_s, err_msg)
                elif _ALLOWANCE_402_RE.search(err_msg):
                    if latest_402 is None or ts_s > latest_402[0]:
                        latest_402 = _allowance_402(ts_s, err_msg)
            elif _is_completed_turn(data):
                if latest_success_ts is None or ts_s > latest_success_ts:
                    latest_success_ts = ts_s
            final = is_error or _is_completed_turn(data)
            known = messages.get(mid)
            # One message counts once. A finished sidecar copy beats a partial database copy,
            # so final token counts recorded elsewhere are the ones priced.
            if known is None or (final and not known.get("final")):
                messages[mid] = {
                    "id": mid,
                    "model": model_id,
                    "tokens": data.get("tokens") if isinstance(data.get("tokens"), dict) else {},
                    "ts_s": ts_s,
                    "is_error": is_error,
                    "final": final,
                }

        # Aggregate 30d tokens and USD spend.
        totals = {"input": 0, "output": 0, "reasoning": 0, "cacheRead": 0, "cacheWrite": 0}
        usd_30d = 0.0
        for msg in messages.values():
            tokens = msg["tokens"]
            if not isinstance(tokens, Mapping):
                continue
            cache = tokens.get("cache") if isinstance(tokens.get("cache"), Mapping) else {}
            for key, raw_v in (
                ("input", tokens.get("input")),
                ("output", tokens.get("output")),
                ("reasoning", tokens.get("reasoning")),
                ("cacheRead", cache.get("read")),
                ("cacheWrite", cache.get("write")),
            ):
                if isinstance(raw_v, (int, float)) and not isinstance(raw_v, bool) and raw_v > 0:
                    totals[key] += int(raw_v)
            usd_30d += _price_tokens(msg["model"], tokens)
        usd_30d = round(usd_30d, 4)

        state, state_read_error = self._read_usage_state_safe(number)
        # A failed database scan or an unreadable state file leaves the slot's health unknown.
        # Selection treats that as unavailable rather than as zero spend.
        health_error: str | None = scan.get("scan_error") or sidecar_error or state_read_error
        if not db_path.is_file() or db_path.is_symlink():
            # An enrolled slot always has a credential database; without one it cannot run.
            health_error = "the OpenCode database is missing"
        def _transitions(st: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
            updates: dict[str, Any] = {}
            should_notify_402 = False

            # 1. Terminal pilot sunset check (no auto-recovery).
            if st.get("pilotExpired") or latest_ineligible is not None:
                if not st.get("pilotExpired"):
                    updates["pilotExpired"] = True
                    updates["resetsAt"] = None
                    updates["resetsAtEstimated"] = False
                    updates["exhaustedAt"] = None
                    updates["pilotExpiredMessage"] = latest_ineligible[1] if latest_ineligible else None
            else:
                # 2. Automatic 402 capture from session_message.
                if latest_402 is not None:
                    err_ts, resets_iso, err_msg, estimated = latest_402
                    resets_ts = _parse_iso_ts(resets_iso)
                    stored_exh_ts = _parse_iso_ts(st.get("exhaustedAt"))
                    superseded_by_success = latest_success_ts is not None and latest_success_ts > err_ts
                    already_expired = resets_ts is not None and now >= resets_ts
                    is_newer_402 = stored_exh_ts is None or err_ts > stored_exh_ts + 0.001
                    dismissed_ts = _parse_iso_ts(st.get("dismissed402At"))
                    was_dismissed = dismissed_ts is not None and err_ts <= dismissed_ts
                    if is_newer_402 and not was_dismissed and not superseded_by_success and not already_expired:
                        new_exh = _iso_utc_ms(err_ts)
                        updates["exhaustedAt"] = new_exh
                        updates["resetsAt"] = resets_iso
                        updates["resetsAtEstimated"] = estimated
                        updates["exhaustedMessage"] = err_msg
                        if usd_30d > 0 or not st.get("learnedCapUsd"):
                            updates["learnedCapUsd"] = usd_30d
                        if persist_updates and st.get("notified402At") != new_exh:
                            updates["notified402At"] = new_exh
                            should_notify_402 = True

                # 3. Evidence-based auto-recovery on stored exhaustion.
                eff_exh = updates.get("exhaustedAt", st.get("exhaustedAt"))
                eff_resets = updates.get("resetsAt", st.get("resetsAt"))
                if eff_exh:
                    exh_ts = _parse_iso_ts(eff_exh)
                    resets_ts = _parse_iso_ts(eff_resets)
                    # Bounded fallback if an older state file has exhaustedAt without resetsAt.
                    if resets_ts is None and exh_ts is not None:
                        eff_resets = iso_utc(exh_ts + 86400)
                        resets_ts = exh_ts + 86400
                        updates["resetsAt"] = eff_resets
                        updates["resetsAtEstimated"] = True
                    time_recovered = resets_ts is not None and now >= resets_ts
                    turn_recovered = (
                        exh_ts is not None
                        and latest_success_ts is not None
                        and latest_success_ts > exh_ts
                    )
                    if time_recovered or turn_recovered:
                        updates["exhaustedAt"] = None
                        updates["resetsAt"] = None
                        updates["resetsAtEstimated"] = False
                        updates["exhaustedMessage"] = None
            return updates, should_notify_402

        updates, should_notify_402 = _transitions(state)
        if updates:
            state.update(updates)
            if persist_updates and state_read_error is None:
                # Commit against the state as it is under the lock (clear-exhausted may have run
                # since the first read), and notify only for a transition that was committed.
                should_notify_402 = False
                with contextlib.suppress(OpenCodeUltraError, LockError), contextlib.ExitStack() as stack:
                    # Take the roster lock before the slot lock, in the order remove uses, and
                    # save only while the same account still owns the slot. A remove that finished
                    # after the scan began must not get its state file back, or a later enrollment
                    # reusing the number would inherit the removed account's exhaustion.
                    if not roster_locked:
                        stack.enter_context(self._lock())
                    owner = self._roster()["accounts"].get(number)
                    if owner is not None and owner.get("sub") == acct.get("sub"):
                        stack.enter_context(self._account_lock(number))
                        fresh, fresh_err = self._read_usage_state_safe(number)
                        if fresh_err is None:
                            fresh_updates, should_notify_402 = _transitions(fresh)
                            if fresh_updates:
                                fresh.update(fresh_updates)
                                self._write_usage_state(number, fresh)
                            state = fresh

        if should_notify_402 and persist_updates:
            self._notify_402(
                number,
                str(acct["email"]),
                str(acct["sub"]),
                state.get("resetsAt"),
                state.get("learnedCapUsd"),
            )

        live_session = self.is_live_locked(number)

        if state.get("pilotExpired"):
            return {
                "usage_entry": UsageEntry(
                    sentinel=USAGE_PILOT_EXPIRED,
                    last_good=None,
                    fetched_at=now,
                    age_s=0.0,
                    last_error=state.get("pilotExpiredMessage") or "Google AI Ultra pilot expired",
                ),
                "state": state,
                "usd_30d": usd_30d,
                "tokens_30d": totals,
                "live_session": live_session,
                "exhausted": True,
                "pilot_expired": True,
                "refresh_conflict": False,
                "health_error": health_error,
            }

        if state.get("refreshConflict"):
            return {
                "usage_entry": UsageEntry(
                    sentinel=USAGE_REFRESH_CONFLICT,
                    last_good=None,
                    fetched_at=now,
                    age_s=0.0,
                    last_error="Refresh token diverged; run ccswap opencode-ultra login --reauth",
                ),
                "state": state,
                "usd_30d": usd_30d,
                "tokens_30d": totals,
                "live_session": live_session,
                "exhausted": False,
                "pilot_expired": False,
                "refresh_conflict": True,
                "health_error": health_error,
            }

        resets_ts = _parse_iso_ts(state.get("resetsAt"))
        is_exhausted = bool(state.get("exhaustedAt")) and (resets_ts is None or now < resets_ts)
        learned_cap = state.get("learnedCapUsd")
        has_cap = isinstance(learned_cap, (int, float)) and not isinstance(learned_cap, bool) and learned_cap > 0

        if is_exhausted:
            pct = 100.0
            limit_val: float | None = round(float(learned_cap), 2) if has_cap else round(usd_30d, 2)
        elif has_cap:
            pct = round(min(99.0, max(0.0, (usd_30d / float(learned_cap)) * 100.0)), 1)
            limit_val = round(float(learned_cap), 2)
        else:
            pct = 0.0
            limit_val = None

        spend_dict: dict[str, Any] = {
            "used": usd_30d,
            "limit": limit_val,
            "pct": pct,
            "currency": "USD",
        }
        if is_exhausted:
            spend_dict["limit_reached"] = True
            if state.get("resetsAt"):
                spend_dict["resets_at"] = state["resetsAt"]

        scoped_entry: dict[str, Any] = {
            "name": "30d Ultra",
            "window": "30d",
            "pct": pct,
        }
        if is_exhausted and state.get("resetsAt"):
            scoped_entry["resets_at"] = state["resetsAt"]

        usage_dict = {
            "spend": spend_dict,
            "scoped": [scoped_entry],
        }
        return {
            "usage_entry": UsageEntry(
                last_good=usage_dict,
                fetched_at=now,
                age_s=0.0,
                last_error=health_error,
            ),
            "state": state,
            "usd_30d": usd_30d,
            "tokens_30d": totals,
            "live_session": live_session,
            "exhausted": is_exhausted,
            "pilot_expired": False,
            "refresh_conflict": False,
            "health_error": health_error,
        }

    def record_402(
        self,
        identifier: str,
        *,
        resets_at: str | None,
        message: str | None = None,
        at_ts: str | None = None,
    ) -> dict[str, Any]:
        """Record an explicit HTTP 402 monthly exhaustion report from an external caller."""
        now = time.time()
        at_epoch = _parse_iso_ts(at_ts) if at_ts else now
        if at_epoch is None:
            raise OpenCodeUltraError(f"Invalid --at timestamp: {at_ts!r}")
        if resets_at is not None and _parse_iso_ts(resets_at) is None:
            raise OpenCodeUltraError(f"Invalid --resets-at timestamp: {resets_at!r}")

        with self._slot_write_guard(identifier) as (number, data):
            acct = data["accounts"][number]
            # Strict read: an unreadable state file fails the report and stays untouched, so
            # refreshConflict, pilotExpired and the learned cap are never reset by accident.
            state = self._read_usage_state(number)
            # A report at or before the stored exhaustion, or one the user already dismissed,
            # is stale or a duplicate: keep the newer state and do not notify again.
            for marker in ("exhaustedAt", "dismissed402At"):
                marker_ts = _parse_iso_ts(state.get(marker))
                if marker_ts is not None and at_epoch <= marker_ts:
                    return state
            scanned = self._scan_account_usage(number, acct, now=now, persist_updates=False)
            usd_30d = scanned["usd_30d"]
            state["exhaustedAt"] = _iso_utc_ms(at_epoch)
            state["resetsAt"] = resets_at
            state["exhaustedMessage"] = message or "Monthly Google AI Ultra allowance reached"
            if usd_30d > 0 or not state.get("learnedCapUsd"):
                state["learnedCapUsd"] = usd_30d
            state["notified402At"] = state["exhaustedAt"]
            self._write_usage_state(number, state)

        self._notify_402(number, acct["email"], acct["sub"], resets_at, state.get("learnedCapUsd"))
        return state

    def record_ineligible(self, identifier: str, *, message: str | None = None) -> dict[str, Any]:
        """Record terminal pilot sunset / ineligible-plan status for an account."""
        with self._slot_write_guard(identifier) as (number, _data):
            state = self._read_usage_state(number)
            state["pilotExpired"] = True
            state["resetsAt"] = None
            state["exhaustedAt"] = None
            state["pilotExpiredMessage"] = (
                message or "Account doesn't have an eligible Google AI Ultra plan"
            )
            self._write_usage_state(number, state)
        return state

    # ------------------------------------------------------------------
    # Credential export & three-way reconciliation
    # ------------------------------------------------------------------

    def export_cred(self, identifier: str) -> dict[str, Any]:
        """Export an idle account's google-ai-plan credential row plus pre-flight fingerprints."""
        data = self._roster()
        number = self._resolve(identifier, data)
        with self._account_lock(number), self._exclusive_live_guard(number, "export credential"):
            db_path = self.account_db_path(number, data)
            row = _read_google_credential_row(db_path)
            validated = _validate_credential_value(row["value"])
            return {
                "id": row["id"],
                "integrationID": row["integrationID"],
                "label": row["label"],
                "active": bool(row["active"]),
                "value": row["value"],
                "pre_refresh": validated["refresh"],
                "pre_expires": validated["expires"],
                "pre_sub": validated["sub"],
                "pre_dpop_thumbprint": compute_dpop_thumbprint(validated["dpopKey"]),
            }

    def reconcile_cred(self, identifier: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Three-way reconcile a shadow credential back into canonical opencode.db."""
        data = self._roster()
        number = self._resolve(identifier, data)
        if not isinstance(payload, Mapping):
            raise OpenCodeUltraError("reconcile-cred payload must be a JSON object")
        shadow_raw = payload.get("value") if isinstance(payload.get("value"), dict) else payload.get("shadow")
        pre_refresh = payload.get("pre_refresh")
        if not isinstance(shadow_raw, dict):
            raise OpenCodeUltraError("reconcile-cred payload is missing 'value' credential JSON")
        if not isinstance(pre_refresh, str) or not pre_refresh:
            raise OpenCodeUltraError("reconcile-cred payload is missing 'pre_refresh'")

        shadow = _validate_credential_value(shadow_raw)

        with self._account_lock(number), self._exclusive_live_guard(number, "reconcile credential"):
            db_path = self.account_db_path(number, data)
            _refuse_real_home_write(db_path)
            if not db_path.is_file() or db_path.is_symlink():
                raise OpenCodeUltraError("Canonical OpenCode database is missing")

            conn = sqlite3.connect(str(db_path), timeout=_DB_BUSY_WRITE_MS / 1000.0, isolation_level=None)
            try:
                conn.execute(f"PRAGMA busy_timeout = {_DB_BUSY_WRITE_MS}")
                conn.execute("BEGIN IMMEDIATE")
                cols = {row[1] for row in conn.execute("PRAGMA table_info(credential)").fetchall()}
                order_clause = "ORDER BY active DESC, rowid DESC" if "active" in cols else "ORDER BY rowid DESC"
                row = conn.execute(
                    f"SELECT rowid, value FROM credential WHERE integration_id = ? {order_clause} LIMIT 1",
                    (INTEGRATION_ID,),
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    raise OpenCodeUltraError("Canonical OpenCode database has no google-ai-plan credential")

                rowid, raw_canonical = row
                try:
                    canonical_doc = json.loads(raw_canonical)
                except ValueError as exc:
                    conn.execute("ROLLBACK")
                    raise OpenCodeUltraError(f"Canonical credential JSON is corrupt: {exc}") from None
                canonical = _validate_credential_value(canonical_doc)

                # Verify durable identity: sub, email, and ES256 dpopKey public coords.
                if (
                    shadow["sub"] != canonical["sub"]
                    or shadow["email"] != canonical["email"]
                    or _dpop_public_coords(shadow["dpopKey"]) != _dpop_public_coords(canonical["dpopKey"])
                ):
                    conn.execute("ROLLBACK")
                    raise OpenCodeUltraError(
                        "Shadow credential durable identity (sub/email/dpopKey) does not match canonical account"
                    )

                canon_refresh = canonical["refresh"]
                shadow_refresh = shadow["refresh"]
                merged = json.loads(json.dumps(canonical_doc))
                refresh_adopted = False
                volatile_updated = False

                if shadow_refresh == pre_refresh:
                    # Shadow did not rotate refresh token: keep canonical refresh.
                    pass
                elif canon_refresh == pre_refresh:
                    # Canonical unchanged, shadow rotated: adopt shadow refresh token.
                    merged["refresh"] = shadow_refresh
                    refresh_adopted = True
                elif canon_refresh == shadow_refresh:
                    # Both hold the same refresh token.
                    pass
                else:
                    # Both canonical and shadow rotated to different tokens -> quarantine without clobbering DB.
                    conn.execute("ROLLBACK")
                    state = self._read_usage_state(number)
                    state["refreshConflict"] = {
                        "detectedAt": iso_utc(time.time()),
                        "reason": "both canonical and shadow refresh tokens diverged from pre_refresh",
                    }
                    self._write_usage_state(number, state)
                    return {
                        "slot": int(number),
                        "status": "refresh_conflict",
                        "updated": False,
                        "refreshAdopted": False,
                        "volatileUpdated": False,
                    }

                # Monotonic volatile field update: only when shadow.expires > canonical.expires.
                if float(shadow["expires"]) > float(canonical["expires"]):
                    merged["access"] = shadow["access"]
                    merged["expires"] = shadow["expires"]
                    if shadow["dpopNonce"] is not None:
                        merged.setdefault("metadata", {})["dpopNonce"] = shadow["dpopNonce"]
                    volatile_updated = True

                if not refresh_adopted and not volatile_updated:
                    conn.execute("COMMIT")
                    return {
                        "slot": int(number),
                        "status": "unchanged",
                        "updated": False,
                        "refreshAdopted": False,
                        "volatileUpdated": False,
                    }

                encoded = json.dumps(merged, ensure_ascii=True, separators=(",", ":"))
                now_ms = int(time.time() * 1000)
                if "time_updated" in cols:
                    conn.execute(
                        "UPDATE credential SET value = ?, time_updated = ? WHERE rowid = ?",
                        (encoded, now_ms, rowid),
                    )
                else:
                    conn.execute("UPDATE credential SET value = ? WHERE rowid = ?", (encoded, rowid))
                conn.execute("COMMIT")
                return {
                    "slot": int(number),
                    "status": "updated",
                    "updated": True,
                    "refreshAdopted": refresh_adopted,
                    "volatileUpdated": volatile_updated,
                }
            except sqlite3.Error as exc:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise OpenCodeUltraError(f"Failed to reconcile OpenCode credential: {exc}") from None
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # Provider protocol: snapshots, list, status, usage, disable, standby, remove
    # ------------------------------------------------------------------

    def accounts_snapshot(self, fetch: set[str] | None = None) -> AccountsSnapshot:
        del fetch
        now = time.time()
        if not self.sequence_file.exists() and not self.sequence_file.is_symlink():
            data: dict[str, Any] = {"version": 1, "accounts": {}}
        else:
            data = self._roster()
        snaps: list[AccountSnapshot] = []
        for number in sorted(data["accounts"], key=int):
            acct = data["accounts"][number]
            scanned = self._scan_account_usage(number, acct, now=now)
            snaps.append(
                AccountSnapshot(
                    number=number,
                    email=acct["email"],
                    org_name=f"{PROVIDER_LABEL} Google AI Ultra",
                    org_uuid="",
                    is_active=False,
                    kind="oauth",
                    switchable=False,
                    usage=scanned["usage_entry"],
                    disabled=bool(acct.get("disabled")),
                    standby=bool(acct.get("standby")),
                )
            )
        credit_rows, _ = self._credit_rows()
        for row in credit_rows:
            snaps.append(self._credit_snapshot(row, now))
        return AccountsSnapshot(None, tuple(snaps), now)

    def snapshot_stamp(self) -> tuple | None:
        """Change token for :meth:`accounts_snapshot` while there is no account
        or credit key. None once there is one: a pass then reads OpenCode's own
        databases, which every session writes to."""
        files = (self.sequence_file, self.credit_keys.registry_file)
        return None if any(os.path.lexists(path) for path in files) else stat_stamp(files)

    def snapshot_due_at(self, snapshot: AccountsSnapshot, *, store_only: bool = False) -> float:
        """Without accounts nothing moves with the clock."""
        return math.inf

    @staticmethod
    def _credit_usage_dict(row: Mapping[str, Any]) -> dict[str, Any]:
        from ccswap.gemini_credits import UNAVAILABLE_STATUSES

        spent = row.get("spentUsd") or 0.0
        unavailable = row["status"] in UNAVAILABLE_STATUSES
        pct = 100.0 if unavailable else row.get("pct", 0.0)
        spend: dict[str, Any] = {
            "used": spent,
            "limit": row.get("ceilingUsd"),
            "pct": pct,
            "currency": "USD",
        }
        scoped: dict[str, Any] = {"name": f"Credits ({row['status']})", "window": "cycle", "pct": pct}
        if unavailable:
            spend["limit_reached"] = True
            resets = row.get("depletedUntil") if row["status"] == "depleted-until-reset" else None
            if resets:
                spend["resets_at"] = resets
                scoped["resets_at"] = resets
        return {"spend": spend, "scoped": [scoped]}

    def _credit_snapshot(self, row: Mapping[str, Any], now: float) -> AccountSnapshot:
        detail = None
        if row["status"] == "free-tier-unavailable":
            detail = "Project answers as free tier (limit 0); credits unavailable"
        elif row["status"] == "invalid-key":
            detail = "Google rejected the key; rotate it with keys add --replace"
        elif row["status"] == "spend-unreadable":
            detail = "Spend could not be counted; key held back until it can"
        elif row["status"] == "unknown":
            detail = "Not verified yet (probe pending)"
        return AccountSnapshot(
            number=str(row["number"]),
            email=row["label"],
            org_name=f"{PROVIDER_LABEL} Gemini API credits",
            org_uuid="",
            is_active=False,
            kind="api_key",
            switchable=False,
            usage=UsageEntry(
                last_good=self._credit_usage_dict(row),
                fetched_at=now,
                age_s=0.0,
                last_error=detail,
            ),
            disabled=bool(row.get("disabled")),
            standby=False,
        )

    def list_payload(self, sort: str | None = None) -> dict[str, Any]:
        del sort
        now = time.time()
        if not self.sequence_file.exists() and not self.sequence_file.is_symlink():
            data: dict[str, Any] = {"version": 1, "accounts": {}}
        else:
            data = self._roster()
        rows: list[dict[str, Any]] = []
        for number in sorted(data["accounts"], key=int):
            acct = data["accounts"][number]
            scanned = self._scan_account_usage(number, acct, now=now)
            entry: UsageEntry = scanned["usage_entry"]
            state = scanned["state"]
            row = {
                "number": int(number),
                "email": acct["email"],
                "active": False,
                "disabled": bool(acct.get("disabled")),
                "standby": bool(acct.get("standby")),
                "liveSession": scanned["live_session"],
                "resetsAt": None if scanned["pilot_expired"] else state.get("resetsAt"),
                "learnedCapUsd": state.get("learnedCapUsd"),
                "tokens30d": scanned["tokens_30d"],
                **usage_row_fields(
                    entry.decision_value(),
                    usage_fetched_at=entry.fetched_at,
                    usage_age_s=entry.age_s,
                    last_good_usage=entry.last_good,
                    last_error=entry.last_error,
                ),
            }
            if scanned["pilot_expired"]:
                row["pilotExpired"] = True
            if scanned["refresh_conflict"]:
                row["refreshConflict"] = True
            rows.append(row)
        credit_rows, credit_error = self._credit_rows()
        payload: dict[str, Any] = {
            "schemaVersion": SCHEMA_VERSION,
            "provider": PROVIDER_ID,
            "activeAccountNumber": None,
            "accounts": rows,
            "creditKeys": credit_rows,
        }
        if credit_error:
            payload["creditKeysError"] = credit_error
        return payload

    def list_accounts(self, json_output: bool = False, sort: str | None = None) -> dict[str, Any]:
        payload = self.list_payload(sort=sort)
        if json_output:
            print(json.dumps(payload, indent=2))
            return payload
        if not payload["accounts"] and not payload.get("creditKeys"):
            if payload.get("creditKeysError"):
                # A failed credit inventory is not an empty one.
                self._print_credit_rows([], payload["creditKeysError"])
            else:
                print("No managed OpenCode Ultra accounts")
            return payload
        mode = load_ui_settings(paths.get_backup_root()).effective_quota_display
        for acct in payload["accounts"]:
            flags = []
            if acct["liveSession"]:
                flags.append("live")
            if acct["disabled"]:
                flags.append("disabled")
            if acct["standby"]:
                flags.append("standby")
            suffix = f" ({', '.join(flags)})" if flags else ""
            print(f"{acct['number']:>2}  {acct['email']}  [{PROVIDER_LABEL}]{suffix}")
            status = acct["usageStatus"]
            if status != "ok":
                print(f"    status: {status}")
            elif acct["usage"]:
                spend = acct["usage"].get("spend") or {}
                used = spend.get("used", 0.0)
                limit = spend.get("limit")
                cap_str = f" / ${limit:.2f}" if isinstance(limit, (int, float)) else " (uncalibrated)"
                lim_mark = " [402 exhausted]" if spend.get("limitReached") else ""
                print(f"    30d spend: ${used:.2f}{cap_str}{lim_mark}")
                for win in acct["usage"].get("scoped", []):
                    reset = f" · resets {win['resetsAt']}" if win.get("resetsAt") else ""
                    print(f"    {win['name']}: {mode.label(win['pct'])}{reset}")
        self._print_credit_rows(payload.get("creditKeys") or [], payload.get("creditKeysError"))
        return payload

    @staticmethod
    def _print_credit_rows(rows: list[dict[str, Any]], error: str | None = None) -> None:
        if error:
            print(f"Gemini API credit keys: {error}")
        for row in rows:
            flags = [f for f, on in (("live", row.get("liveSession")), ("disabled", row.get("disabled"))) if on]
            suffix = f" ({', '.join(flags)})" if flags else ""
            print(f"{row['number']:>3}  {row['label']}  [Gemini API credits]{suffix}")
            spent = row.get("spentUsd")
            spent_str = f"${spent:.2f}" if isinstance(spent, (int, float)) else "unknown"
            print(
                f"    status: {row['status']}  cycle spend: {spent_str} / ${row['ceilingUsd']:.2f} ceiling"
                f" (grant ${row['grantUsd']:.2f}, resets {row['resetsAt']})"
            )
            if row["status"] == "depleted-until-reset" and row.get("depletedUntil"):
                print(f"    depleted until {row['depletedUntil']} (then re-probed)")
            if row.get("lastProbeAt"):
                print(
                    f"    last probe {row['lastProbeAt']}: {row.get('lastProbeResult')}"
                    f" (HTTP {row.get('lastProbeStatus')}); next allowed {row.get('nextProbeAt')}"
                )

    def status(self, json_output: bool = False) -> dict[str, Any]:
        payload = self.list_payload()
        summary = {
            "schemaVersion": SCHEMA_VERSION,
            "provider": PROVIDER_ID,
            "activeAccountNumber": None,
            "accountCount": len(payload["accounts"]),
            "liveSessions": [a["number"] for a in payload["accounts"] if a["liveSession"]],
            "accounts": payload["accounts"],
            "creditKeys": payload.get("creditKeys", []),
            "creditKeysUsable": [k["id"] for k in payload.get("creditKeys", []) if k.get("usable")],
        }
        if payload.get("creditKeysError"):
            summary["creditKeysError"] = payload["creditKeysError"]
        if json_output:
            print(json.dumps(summary, indent=2))
        elif not payload["accounts"] and not summary["creditKeys"] and not summary.get("creditKeysError"):
            print("No managed OpenCode Ultra accounts")
        else:
            live = ", ".join(str(n) for n in summary["liveSessions"]) or "none"
            print(f"{PROVIDER_LABEL}: {summary['accountCount']} enrolled account(s), live sessions: {live}")
            usable = ", ".join(summary["creditKeysUsable"]) or "none"
            print(f"Gemini API credit keys: {len(summary['creditKeys'])} enrolled, usable fallback: {usable}")
            self._print_credit_rows(summary["creditKeys"], summary.get("creditKeysError"))
        return summary

    def usage_status(self, json_output: bool = False) -> dict[str, Any]:
        return self.list_accounts(json_output=json_output)

    def add_account(self) -> None:
        result = self.login()
        print(f"Enrolled OpenCode Ultra account {result['number']}: {result['email']}")

    def set_account_disabled(self, identifier: str, disabled: bool) -> None:
        roster = self._roster() if self.sequence_file.exists() else {"accounts": {}}
        key_id = self._credit_key_for(identifier, roster)
        if key_id is not None:
            self.credit_keys.update_settings(key_id, disabled=disabled)
            verb = "Disabled" if disabled else "Enabled"
            print(f"{verb} Gemini API credit key {key_id}")
            return
        with self._lock():
            data = self._roster()
            number = self._resolve(identifier, data)
            acct = data["accounts"][number]
            acct["disabled"] = bool(disabled)
            self._write_json(self.sequence_file, data)
        verb = "Disabled" if disabled else "Enabled"
        print(f"{verb} OpenCode Ultra account {number}: {acct['email']}")

    def set_account_standby(self, identifier: str, standby: bool) -> tuple[str, str]:
        roster = self._roster() if self.sequence_file.exists() else {"accounts": {}}
        if self._credit_key_for(identifier, roster) is not None:
            raise OpenCodeUltraError("Credit keys have no standby mode; they are always the fallback after Ultra slots")
        with self._lock():
            data = self._roster()
            number = self._resolve(identifier, data)
            acct = data["accounts"][number]
            acct["standby"] = bool(standby)
            self._write_json(self.sequence_file, data)
            return number, acct["email"]

    def standby_accounts(self) -> list[tuple[str, str]]:
        accounts = self._roster()["accounts"]
        return [(n, accounts[n]["email"]) for n in sorted(accounts, key=int) if accounts[n].get("standby")]

    def clear_exhausted(self, identifier: str) -> dict[str, Any]:
        """Manually clear stored exhaustion/reset markers for a slot."""
        with self._slot_write_guard(identifier) as (number, _data):
            # Strict read: on an unreadable state file, fail and leave it untouched rather than
            # overwrite refreshConflict, pilotExpired or the learned cap with a fresh document.
            state = self._read_usage_state(number)
            state["exhaustedAt"] = None
            state["resetsAt"] = None
            state["resetsAtEstimated"] = False
            state["exhaustedMessage"] = None
            # Remember what was dismissed so the next scan does not replay the same 402 event
            # from the database or the sidecar. A 402 that happens after this still counts.
            state["dismissed402At"] = _iso_utc_ms(time.time())
            self._write_usage_state(number, state)
            return state

    def remove_account(
        self, identifier: str, assume_yes: bool = False, shown: dict | None = None
    ) -> None:
        roster = self._roster() if self.sequence_file.exists() else {"accounts": {}}
        key_id = self._credit_key_for(identifier, roster)
        if key_id is not None:
            check_shown(shown, identifier, f"Gemini API key {key_id}")
            if not assume_yes and input(f"Remove Gemini API credit key {key_id}? [y/N] ").lower() != "y":
                return
            self.credit_keys.remove(key_id)
            print(f"Removed Gemini API credit key {key_id} (spend ledger kept)")
            return
        confirmed: tuple[str, str] | None = None
        if not assume_yes:
            # Ask before taking the locks: a prompt left open would stall concurrent runs.
            preview = self._roster()
            number = self._resolve(identifier, preview)
            if input(f"Remove OpenCode Ultra account {number}? [y/N] ").lower() != "y":
                return
            confirmed = (number, str(preview["accounts"][number]["sub"]))
        with self._lock():
            data = self._roster()
            number = self._resolve(identifier, data)
            check_shown(shown, number, data["accounts"][number]["email"])
            if confirmed is not None and confirmed != (number, str(data["accounts"][number]["sub"])):
                raise OpenCodeUltraError(
                    f"OpenCode Ultra accounts changed while confirming; run remove {identifier} again"
                )
            with self._account_lock(number):
                if self.is_live_locked(number):
                    raise OpenCodeUltraError(
                        f"Account {number} has an active live session; stop it before removing"
                    )
                xdg_dir = self.account_xdg_dir(number, data)
                # Delete the credentials first and drop the roster entry only once that worked,
                # so a failed cleanup reports an error and can be retried by slot number.
                try:
                    if xdg_dir.is_symlink():
                        _refuse_real_home_write(xdg_dir)
                        xdg_dir.unlink()
                    elif xdg_dir.exists():
                        _refuse_real_home_write(xdg_dir)
                        shutil.rmtree(xdg_dir)
                    for path in (
                        self.usage_state_path(number),
                        self.sidecar_usage_path(number),
                        self.live_lock_path(number),
                    ):
                        if path.exists() or path.is_symlink():
                            _refuse_real_home_write(path)
                            path.unlink(missing_ok=True)
                except OSError as exc:
                    raise OpenCodeUltraError(
                        f"Could not delete OpenCode Ultra account {number}'s files ({exc.strerror}); "
                        "fix the permissions and run remove again"
                    ) from None
                data["accounts"].pop(number)
                self._write_json(self.sequence_file, data)
            lock_file = self.account_lock_path(number)
            if lock_file.exists() or lock_file.is_symlink():
                _refuse_real_home_write(lock_file)
                lock_file.unlink(missing_ok=True)
        print(f"Removed OpenCode Ultra account {number}")

    # ------------------------------------------------------------------
    # Account selection & fail-closed runner
    # ------------------------------------------------------------------

    def _account_unavailability_reason(
        self,
        number: str,
        acct: Mapping[str, Any],
        *,
        check_live_lock: bool,
        persist_updates: bool = False,
        roster_locked: bool = False,
    ) -> str | None:
        if acct.get("disabled"):
            return f"account {number} ({acct['email']}) is disabled"
        scanned = self._scan_account_usage(
            number, acct, persist_updates=persist_updates, roster_locked=roster_locked
        )
        if scanned["pilot_expired"]:
            return f"account {number} ({acct['email']}) pilot has expired"
        if scanned["refresh_conflict"]:
            return f"account {number} ({acct['email']}) has a refresh_conflict (run login --reauth {number})"
        if scanned["exhausted"]:
            reset = scanned["state"].get("resetsAt")
            suffix = f" until {reset}" if reset else ""
            return f"account {number} ({acct['email']}) is exhausted{suffix}"
        if scanned.get("health_error"):
            return f"account {number} ({acct['email']}) health is unknown: {scanned['health_error']}"
        if check_live_lock and scanned["live_session"]:
            return f"account {number} ({acct['email']}) has an active live session"
        return None

    def auto_pick_account(
        self,
        *,
        persist_updates: bool = False,
        strategy: str = "lowest-spend",
        roster_locked: bool = False,
    ) -> str | None:
        """Pick an available account.

        - ``lowest-spend`` (default): lowest 30d USD spend, skipping live-locked accounts.
        - ``sticky``: keep the slot the last sticky launch used (ignoring live-session locks so
          a single client instance reliably resumes sessions across idle restarts) for as long
          as it stays healthy, and move to the first healthy slot in slot order only when it
          hits 402, is disabled, expires, or is removed. With ``persist_updates`` the choice
          is saved so a slot that recovers later does not pull launches back to it.
        """
        data = self._roster()
        accounts = data["accounts"]
        if not accounts:
            return None
        regular: list[tuple[float, int, str]] = []
        standby: list[tuple[float, int, str]] = []
        now = time.time()
        sticky = strategy == "sticky"
        for number in sorted(accounts, key=int):
            acct = accounts[number]
            if acct.get("disabled"):
                continue
            scanned = self._scan_account_usage(
                number, acct, now=now, persist_updates=persist_updates, roster_locked=roster_locked
            )
            if (
                scanned["pilot_expired"]
                or scanned["refresh_conflict"]
                or scanned["exhausted"]
                or scanned.get("health_error")
                or (not sticky and scanned["live_session"])
            ):
                continue
            sort_key = 0.0 if sticky else scanned["usd_30d"]
            entry = (sort_key, int(number), number)
            if acct.get("standby"):
                standby.append(entry)
            else:
                regular.append(entry)
        pool = regular or standby
        if not pool:
            return None
        pool.sort()
        if not sticky:
            return pool[0][2]
        pinned = self._read_sticky_choice()
        for _key, _num, number in pool:
            if pinned is not None and pinned == (number, accounts[number].get("sub")):
                return number
        choice = pool[0][2]
        if persist_updates:
            with contextlib.suppress(OpenCodeUltraError):
                self._write_json(self.sticky_file, {"number": choice, "sub": accounts[choice].get("sub")})
        return choice

    def _read_sticky_choice(self) -> tuple[str, str] | None:
        """The slot the last sticky launch used, as ``(number, sub)``; None when unset or unreadable."""
        if not self.sticky_file.exists() and not self.sticky_file.is_symlink():
            return None
        try:
            doc = self._read_json(self.sticky_file)
        except OpenCodeUltraError:
            return None
        number, sub = doc.get("number"), doc.get("sub")
        if isinstance(number, str) and isinstance(sub, str):
            return number, sub
        return None

    def exec_run(
        self,
        opencode_args: list[str],
        *,
        account: str | None = None,
        auto_pick: bool = False,
        strategy: str = "lowest-spend",
        fail_closed: bool = False,
        quiet: bool = False,
        credit_key: str | None = None,
        credit_fallback: bool = True,
    ) -> None:
        """Exec opencode under isolated XDG custody and an inherited LOCK_SH.

        Auto-pick order: Ultra OAuth slots (existing strategy), then Gemini API
        credit keys whose status is ok, then fail closed.
        """
        _require_posix("run")
        opencode_bin = resolve_opencode_bin()

        # Short-circuit pure metadata queries before account lookup or --fail-closed checks.
        if len(opencode_args) == 1 and opencode_args[0] in ("--version", "-v", "--help", "-h"):
            meta_root = self.backup_dir / "meta-xdg"
            self._ensure_private_dir(meta_root)
            for rel in ("data", "config/opencode", "cache", "state"):
                self._ensure_private_dir(meta_root / rel)
            env = build_isolated_env(meta_root)
            # Pass the env to exec rather than rewriting os.environ: if exec fails, this
            # process (and ccswap's own XDG data path) keeps its environment.
            os.execve(opencode_bin, [opencode_bin, *opencode_args], env)
            return

        if credit_key is not None:
            self._run_on_credit_key(credit_key, opencode_bin, opencode_args, fail_closed=fail_closed, quiet=quiet)
            return

        # Select the Ultra slot and take its shared live lock while holding the roster lock, so
        # two concurrent lowest-spend launches cannot both pick the same idle slot and
        # remove_account cannot delete the slot in between. The roster lock is released before
        # exec, and before any credit key fallback (which may probe the network).
        fd: int | None = None
        with self._lock():
            if not self.sequence_file.exists() and not self.sequence_file.is_symlink():
                data: dict[str, Any] = {"version": 1, "accounts": {}}
            else:
                data = self._roster()
            selected: str | None = None
            reason: str | None = None

            if account is not None:
                try:
                    selected = self._resolve(account, data)
                except OpenCodeUltraError as exc:
                    reason = str(exc)
                else:
                    # Persist what the scan finds (a new 402, an expired plan) so a client that
                    # only ever launches through the runner still records caps and gets notified.
                    reason = self._account_unavailability_reason(
                        selected,
                        data["accounts"][selected],
                        check_live_lock=False,
                        persist_updates=True,
                        roster_locked=True,
                    )
            else:
                # Default to auto-pick when no explicit --account is given.
                del auto_pick
                selected = (
                    self.auto_pick_account(strategy=strategy, persist_updates=True, roster_locked=True)
                    if data["accounts"]
                    else None
                )
                if selected is None:
                    reason = "no available OpenCode Ultra account"

            if selected is not None and reason is None:
                acct = data["accounts"][selected]
                xdg_root = self.account_xdg_dir(selected, data)
                for rel in ("data/opencode", "config/opencode", "cache", "state"):
                    self._ensure_private_dir(xdg_root / rel)
                cfg_path = xdg_root / "config" / "opencode" / "opencode.json"
                if not cfg_path.exists():
                    self._write_json(cfg_path, CLEAN_OPENCODE_CONFIG)

                self._ensure_private_dir(self.locks_dir)
                lock_path = self.live_lock_path(selected)
                _refuse_real_home_write(lock_path)
                fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
                try:
                    os.fchmod(fd, 0o600)
                    fcntl.flock(fd, fcntl.LOCK_SH)
                except BaseException:
                    with contextlib.suppress(OSError):
                        os.close(fd)
                    raise

        if fd is None:
            if account is None and credit_fallback:
                try:
                    key_id, key_reasons = self.credit_keys.pick(probe=True)
                except ClaudeSwitchError as exc:
                    key_id, key_reasons = None, [str(exc)]
                if key_id is not None:
                    self._run_on_credit_key(key_id, opencode_bin, opencode_args, fail_closed=fail_closed, quiet=quiet)
                    return
                if key_reasons:
                    reason = (reason or "no available OpenCode Ultra account") + "; " + "; ".join(key_reasons)
            msg = f"ccswap opencode-ultra run: {reason or 'no available account'}"
            if fail_closed:
                print(msg, file=sys.stderr)
                sys.exit(3)
            raise OpenCodeUltraError(msg)

        try:
            if not quiet and sys.stdout.isatty():
                print(
                    f"ccswap opencode-ultra run: account {selected} ({acct['email']})",
                    file=sys.stderr,
                )
            os.set_inheritable(fd, True)
            env = build_isolated_env(xdg_root)
            os.execve(opencode_bin, [opencode_bin, *opencode_args], env)
        except BaseException:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(fd)
            raise

    def _run_on_credit_key(
        self,
        identifier: str,
        opencode_bin: str,
        opencode_args: list[str],
        *,
        fail_closed: bool,
        quiet: bool,
    ) -> None:
        pool = self.credit_keys
        try:
            key_id = pool.resolve(identifier)
            row = pool.key_status(key_id)
            if row["disabled"]:
                raise OpenCodeUltraError(f"credit key {key_id} is disabled")
            if not row["usable"]:
                if row["status"] == "ok":
                    raise OpenCodeUltraError(
                        f"credit key {key_id} has ${row['remainingUsd']:.2f} left under its ceiling"
                    )
                raise OpenCodeUltraError(f"credit key {key_id} is {row['status']}")
            # run rechecks the key under its launch lock and raises if it is no longer usable.
            code = pool.run(key_id, opencode_bin, opencode_args, quiet=quiet)
        except ClaudeSwitchError as exc:
            msg = f"ccswap opencode-ultra run: {exc}"
            if fail_closed:
                print(msg, file=sys.stderr)
                sys.exit(3)
            raise OpenCodeUltraError(msg) from None
        sys.exit(code)

    # ------------------------------------------------------------------
    # Doctor audit
    # ------------------------------------------------------------------

    def doctor(self, *, client_settings_path: Path | None = None) -> dict[str, Any]:
        """Audit custody permissions, config isolation, client settings, wrappers, and account uniqueness.

        ``client_settings_path`` points at an optional client settings JSON file that lists
        ``providerInstances`` (each with ``config.binaryPath`` and an ``environment`` array).
        When given, every instance whose id or binary path mentions ``opencode-ultra`` is checked.
        """
        checks: list[dict[str, Any]] = []
        errors: list[str] = []
        warnings: list[str] = []

        def _record(name: str, ok: bool, detail: str, *, warn: bool = False) -> None:
            checks.append({"name": name, "ok": ok, "detail": detail})
            if not ok:
                if warn:
                    warnings.append(f"{name}: {detail}")
                else:
                    errors.append(f"{name}: {detail}")

        # 1. Required containment flags present in runner constants.
        required_flags = ("OPENCODE_DISABLE_CLAUDE_CODE", "OPENCODE_DISABLE_PROJECT_CONFIG")
        missing_flags = [f for f in required_flags if ISOLATED_OPENCODE_FLAGS.get(f) != "1"]
        _record(
            "containment-flags",
            not missing_flags,
            "all required OPENCODE_DISABLE_* flags pinned to 1"
            if not missing_flags
            else f"missing flags: {', '.join(missing_flags)}",
        )

        # 2. Roster validity & distinct sub/email across slots.
        data: dict[str, Any] = {"version": 1, "accounts": {}}
        try:
            data = self._roster()
            subs = [a["sub"] for a in data["accounts"].values()]
            emails = [a["email"] for a in data["accounts"].values()]
            distinct = len(subs) == len(set(subs)) and len(emails) == len(set(emails))
            _record(
                "roster-uniqueness",
                distinct,
                f"{len(emails)} distinct enrolled account(s)"
                if distinct
                else "duplicate sub or email detected in roster",
            )
        except OpenCodeUltraError as exc:
            _record("roster-uniqueness", False, str(exc))

        # 3. Permissions (0700 dirs, 0600 files) & no real ~/.local symlinks.
        real_local = (Path.home() / ".local").resolve()
        perm_issues: list[str] = []
        symlink_issues: list[str] = []
        config_issues: list[str] = []

        def _check_mode(path: Path, expected: int) -> None:
            if not path.exists():
                return
            if path.is_symlink():
                symlink_issues.append(f"unexpected symlink: {path}")
                return
            actual = stat.S_IMODE(path.stat().st_mode)
            if actual != expected:
                perm_issues.append(f"{path} has mode {oct(actual)}, expected {oct(expected)}")

        if self.backup_dir.exists():
            _check_mode(self.backup_dir, 0o700)
            _check_mode(self.sequence_file, 0o600)
            _check_mode(self.accounts_dir, 0o700)
            _check_mode(self.locks_dir, 0o700)
            for root_str, dirnames, filenames in os.walk(self.backup_dir, followlinks=False):
                root_p = Path(root_str)
                for name in (*dirnames, *filenames):
                    entry = root_p / name
                    if entry.is_symlink():
                        try:
                            target = entry.resolve()
                        except OSError:
                            target = entry
                        if target == real_local or target.is_relative_to(real_local):
                            symlink_issues.append(f"symlink into ~/.local: {entry} -> {target}")
                        else:
                            symlink_issues.append(f"unexpected symlink in custody: {entry}")

        for number in sorted(data["accounts"], key=int):
            xdg = self.account_xdg_dir(number, data)
            _check_mode(xdg, 0o700)
            for rel in ("data", "config", "cache", "state"):
                _check_mode(xdg / rel, 0o700)
            cfg = xdg / "config" / "opencode" / "opencode.json"
            _check_mode(cfg, 0o600)
            _check_mode(xdg / "data" / "opencode" / "opencode.db", 0o600)
            _check_mode(self.usage_state_path(number), 0o600)
            _check_mode(self.sidecar_usage_path(number), 0o600)
            if cfg.is_file() and not cfg.is_symlink():
                raw_cfg = cfg.read_text(encoding="utf-8")
                lowered_cfg = raw_cfg.lower()
                for forbidden in _FORBIDDEN_CONFIG_TOKENS:
                    if forbidden in lowered_cfg:
                        config_issues.append(f"slot {number} opencode.json contains forbidden {forbidden!r}")
            else:
                config_issues.append(f"slot {number} missing opencode.json")

        _record(
            "custody-permissions",
            not perm_issues,
            "all custody dirs 0700 and files 0600" if not perm_issues else "; ".join(perm_issues),
        )
        _record(
            "no-local-symlinks",
            not symlink_issues,
            "no symlinks into ~/.local found" if not symlink_issues else "; ".join(symlink_issues),
        )
        _record(
            "clean-opencode-config",
            not config_issues,
            "all Ultra opencode.json files are clean" if not config_issues else "; ".join(config_issues),
        )

        # 3b. Gemini API credit keys: 0600 custody, clean isolated config, no key in JSON state.
        credit_root = self.credit_keys.root
        if credit_root.exists():
            credit_issues: list[str] = []

            def _credit_mode(path: Path, expected: int) -> None:
                if not path.exists():
                    return
                if path.is_symlink():
                    credit_issues.append(f"unexpected symlink: {path}")
                    return
                actual = stat.S_IMODE(path.stat().st_mode)
                if actual != expected:
                    credit_issues.append(f"{path} has mode {oct(actual)}, expected {oct(expected)}")

            _credit_mode(credit_root, 0o700)
            _credit_mode(self.credit_keys.keys_dir, 0o700)
            key_values: list[str] = []
            try:
                reg = self.credit_keys.registry()
                key_ids = self.credit_keys.ordered_ids(reg)
            except ClaudeSwitchError as exc:
                credit_issues.append(str(exc))
                key_ids = []
            for key_id in key_ids:
                kp = self.credit_keys.key_path(key_id)
                _credit_mode(kp, 0o600)
                if kp.exists() and not kp.is_symlink() and kp.stat().st_nlink != 1:
                    credit_issues.append(f"{kp} is hard-linked (nlink={kp.stat().st_nlink})")
                _credit_mode(self.credit_keys.ledger_path(key_id), 0o600)
                _credit_mode(self.credit_keys.state_path(key_id), 0o600)
                try:
                    key_values.append(self.credit_keys.key_value(key_id))
                except ClaudeSwitchError as exc:
                    credit_issues.append(str(exc))
                xdg = self.credit_keys.xdg_dir(key_id)
                if xdg.is_symlink():
                    credit_issues.append(f"unexpected symlink: {xdg}")
                cfg = xdg / "config" / "opencode" / "opencode.json"
                if cfg.is_symlink():
                    credit_issues.append(f"unexpected symlink: {cfg}")
                elif cfg.is_file():
                    _credit_mode(cfg, 0o600)
                    raw_cfg = cfg.read_text(encoding="utf-8", errors="replace")
                    lowered = raw_cfg.lower()
                    for forbidden in _FORBIDDEN_CONFIG_TOKENS:
                        if forbidden in lowered:
                            credit_issues.append(f"credit key {key_id} opencode.json contains forbidden {forbidden!r}")
                    if "{env:" in raw_cfg:
                        credit_issues.append(f"credit key {key_id} opencode.json references environment secrets")
            for json_file in sorted(credit_root.glob("*.json")) + sorted(credit_root.glob("xdg/*/config/opencode/*.json")):
                if json_file.is_symlink() or not json_file.is_file():
                    continue
                body = json_file.read_text(encoding="utf-8", errors="replace")
                if any(v and v in body for v in key_values):
                    credit_issues.append(f"{json_file} contains a raw key value")
            _record(
                "credit-key-custody",
                not credit_issues,
                f"{len(key_ids)} credit key(s): files 0600, configs clean, no raw key in JSON"
                if not credit_issues
                else "; ".join(credit_issues),
            )

        # 4. Optional client settings and wrapper scripts audit.
        settings_path = client_settings_path
        if settings_path is None:
            _record("client-settings", True, "no client settings file given (skipped)")
        elif settings_path.is_file():
            try:
                client_doc = json.loads(settings_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                _record("client-settings", False, f"cannot parse {settings_path}: {exc}")
            else:
                instances = client_doc.get("providerInstances") if isinstance(client_doc, dict) else None
                if not isinstance(client_doc, dict):
                    _record(
                        "client-settings",
                        False,
                        f"{settings_path} must hold a JSON object, not {type(client_doc).__name__}",
                    )
                elif instances is None:
                    _record("client-settings", True, "no providerInstances configured yet")
                elif not isinstance(instances, (dict, list)):
                    _record("client-settings", False, "providerInstances must be a JSON object or array")
                else:
                    if isinstance(instances, dict):
                        normalized_instances = [
                            {"instanceId": key, **val}
                            for key, val in instances.items()
                            if isinstance(val, dict)
                        ]
                    else:
                        normalized_instances = [inst for inst in instances if isinstance(inst, dict)]
                    ultra_instances = [
                        inst
                        for inst in normalized_instances
                        if (
                            "opencode-ultra" in str(inst.get("instanceId") or "").lower()
                            or (
                                isinstance(inst.get("config"), dict)
                                and "opencode-ultra" in str(inst["config"].get("binaryPath") or "").lower()
                            )
                        )
                    ]
                    client_issues: list[str] = []
                    wrapper_issues: list[str] = []
                    for inst in ultra_instances:
                        iid = str(inst.get("instanceId") or "<unnamed>")
                        env_field = inst.get("environment")
                        if env_field is not None:
                            if not isinstance(env_field, list):
                                client_issues.append(
                                    f"{iid}: environment must be a JSON array of {{name, value}}, not {type(env_field).__name__}"
                                )
                            else:
                                for idx, item in enumerate(env_field):
                                    if not isinstance(item, dict) or not isinstance(item.get("name"), str) or "value" not in item:
                                        client_issues.append(f"{iid}: malformed environment entry at index {idx}")
                        cfg_obj = inst.get("config")
                        bin_path = cfg_obj.get("binaryPath") if isinstance(cfg_obj, dict) else None
                        if cfg_obj is not None and not isinstance(cfg_obj, dict):
                            client_issues.append(
                                f"{iid}: config must be a JSON object, not {type(cfg_obj).__name__}"
                            )
                        elif not isinstance(bin_path, str) or not bin_path.strip():
                            client_issues.append(f"{iid}: config.binaryPath is missing")
                        else:
                            expanded = Path(os.path.expanduser(bin_path))
                            if not expanded.is_file() or not os.access(expanded, os.X_OK):
                                wrapper_issues.append(f"{iid}: wrapper not executable at {expanded}")
                            else:
                                body = expanded.read_text(encoding="utf-8", errors="replace")
                                if not _WRAPPER_FORWARDS_ARGS_RE.search(body.replace("\\\n", " ")):
                                    wrapper_issues.append(
                                        f"{iid}: wrapper {expanded} must invoke 'opencode-ultra run ... -- \"$@\"'"
                                    )
                                if "--fail-closed" not in body:
                                    wrapper_issues.append(f"{iid}: wrapper {expanded} missing --fail-closed")
                    _record(
                        "client-settings",
                        not client_issues,
                        f"audited {len(ultra_instances)} Ultra client instance(s)"
                        if not client_issues
                        else "; ".join(client_issues),
                    )
                    _record(
                        "wrapper-scripts",
                        not wrapper_issues,
                        "all referenced Ultra wrappers are executable and fail-closed"
                        if not wrapper_issues
                        else "; ".join(wrapper_issues),
                    )
        else:
            _record("client-settings", False, f"{settings_path} not found")

        return {
            "schemaVersion": SCHEMA_VERSION,
            "provider": PROVIDER_ID,
            "ok": len(errors) == 0,
            "checks": checks,
            "errors": errors,
            "warnings": warnings,
        }
