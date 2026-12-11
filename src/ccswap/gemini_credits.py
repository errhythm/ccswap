"""Gemini API prepaid credit keys as an OpenCode Ultra fallback pool.

Google AI Ultra comes with a monthly Gemini API credit grant on an AI Studio
project. Those credits are spent through a plain Gemini API key, not through
the Ultra OAuth login, so they live here as a second kind of capacity next to
the Ultra OAuth slots:

* Enrollment is by key *file path* only. The key is copied into custody
  (``credit-keys/keys/<id>.key``, mode 0600) and is never printed, logged, or
  written into JSON state. Everything else refers to a key by its short id
  (``a``, ``b``, ...).
* Each key has a spend ledger per billing cycle (cycles roll over at 00:00Z on
  the key's ``resetDay``), a self-imposed ceiling under the grant, and a status:
  ``ok``, ``depleted-until-reset`` (Google's 402 "prepayment credits are
  depleted"), ``free-tier-unavailable`` (the project answers as free tier with
  limit 0, which no reset day fixes), ``ceiling-reached``, or ``unknown``.
* Status changes come from evidence: a cheap probe (one 5-token
  ``gemini-4-hydrogen`` call, at most once per key every 6 hours) or the
  error/success rows OpenCode records while running on the key, harvested with
  the same read-only scanner the Ultra slots use.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ccswap.exceptions import ClaudeSwitchError
from ccswap.locking import FileLock

try:  # POSIX only; on Windows credit keys list fine but refuse to run.
    import fcntl
except ImportError:  # pragma: no cover - exercised on Windows
    fcntl = None  # type: ignore[assignment]

if TYPE_CHECKING:  # pragma: no cover
    from ccswap.opencode_ultra import OpenCodeUltraAccountSwitcher

CREDIT_PROVIDER_ID = "gemini-credits"
CREDIT_PROVIDER_NAME = "Gemini API credits"
CREDIT_KEY_ENV = "GEMINI_CREDIT_KEY"
DEFAULT_CREDIT_MODEL = "gemini-4-neon"
# Models offered by the isolated credit provider. A model requested on the
# command line is added on the fly, so this is only the default menu.
CREDIT_MODELS: tuple[str, ...] = (
    "gemini-4-argon",
    "gemini-4-carbon",
    "gemini-4-neon",
    "gemini-4-hydrogen",
    "gemini-3.5-flash-lite",
)
DEFAULT_CEILING_USD = 95.0
DEFAULT_GRANT_USD = 100.0
DEFAULT_RESET_DAY = 1
FIRST_KEY_NUMBER = 101
PROBE_INTERVAL_S = 6 * 3600
PROBE_MODEL = "gemini-4-hydrogen"
PROBE_MAX_OUTPUT_TOKENS = 5
PROBE_TIMEOUT_S = 15.0
# Refuse to start a session on a key with less than this left under its ceiling.
MIN_HEADROOM_USD = 1.0
WATCH_INTERVAL_S = 15.0
WATCH_KILL_GRACE_S = 10.0
WATCH_MAX_STATUS_FAILURES = 3
_LOCK_TIMEOUT_S = 30.0
# How far before the cycle start a harvest looks for requests that began in the
# previous cycle and finished in this one. Such a request is charged to the cycle
# it completed in.
HARVEST_LOOKBACK_S = 86400.0
_LEDGER_KEEP_DAYS = 400

STATUS_OK = "ok"
STATUS_DEPLETED = "depleted-until-reset"
STATUS_FREE_TIER = "free-tier-unavailable"
STATUS_CEILING = "ceiling-reached"
STATUS_INVALID = "invalid-key"
STATUS_SPEND_UNKNOWN = "spend-unreadable"
STATUS_UNKNOWN = "unknown"
UNAVAILABLE_STATUSES = (STATUS_DEPLETED, STATUS_FREE_TIER, STATUS_CEILING, STATUS_INVALID, STATUS_SPEND_UNKNOWN)
# Statuses a probe can change. Ceiling and spend-unreadable come from ccswap's
# own ledger, so probing Google cannot clear them.
PROBE_RECOVERABLE_STATUSES = (STATUS_UNKNOWN, STATUS_FREE_TIER, STATUS_DEPLETED, STATUS_INVALID)

_KEY_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_]{0,15}$")
_KEY_VALUE_RE = re.compile(r"^[\x21-\x7e]{20,200}$")
# Anything shaped like a Google API key, scrubbed from any text we keep.
_GOOGLE_KEY_SHAPE_RE = re.compile(r"AIza[0-9A-Za-z_\-]{20,}")
_DEPLETED_RE = re.compile(
    r"prepayment\s+credits\s+are\s+depleted|PAYMENT_REQUIRED"
    r"|\b402\b[^\n]{0,80}(?:credit|billing|payment)",
    re.IGNORECASE,
)
# Free tier means a quota limit of exactly 0. A free-tier quota name with a
# positive limit is an ordinary rate limit.
_ZERO_LIMIT_RE = re.compile(r"limit:\s*0(?![\d.])|\"quotaValue\"\s*:\s*\"?0\"?(?![\d.])", re.IGNORECASE)
_QUOTA_RE = re.compile(r"RESOURCE_EXHAUSTED|quota|\b429\b", re.IGNORECASE)
_INVALID_KEY_RE = re.compile(r"API_KEY_INVALID|API key not valid|API key expired", re.IGNORECASE)

Prober = Callable[[str], tuple[int, str]]


class GeminiCreditError(ClaudeSwitchError):
    """Raised for credit-key custody problems. Never carries a key value."""


# ----------------------------------------------------------------------
# Pure helpers
# ----------------------------------------------------------------------


# Evidence timestamp -> the fields that belong to it, dropped together when stale.
_EVIDENCE_FIELDS: dict[str, tuple[str, ...]] = {
    "okAt": (),
    "depletedAt": ("depletedUntil", "depletedMessage"),
    "freeTierAt": ("freeTierMessage",),
    "invalidKeyAt": ("invalidKeyMessage",),
    "lastProbeAt": ("lastProbeStatus", "lastProbeResult"),
}


def _iso(epoch_s: float) -> str:
    # Keep milliseconds when there are any: OpenCode message times carry them, and evidence
    # from the same second must still order correctly.
    spec = "seconds" if float(epoch_s).is_integer() else "milliseconds"
    return datetime.fromtimestamp(epoch_s, tz=timezone.utc).isoformat(timespec=spec).replace("+00:00", "Z")


def _parse_iso(value: object) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (ValueError, OverflowError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _reset_at(year: int, month: int, day: int) -> datetime:
    if month == 12:
        last = 31
    else:
        last = (datetime(year, month + 1, 1) - timedelta(days=1)).day
    return datetime(year, month, min(max(1, day), last), tzinfo=timezone.utc)


def billing_cycle(now: float, reset_day: int) -> tuple[float, float]:
    """(cycle start, next reset) epoch seconds for a cycle resetting at 00:00Z on ``reset_day``.

    A reset day past the end of a short month falls on that month's last day.
    """
    current = datetime.fromtimestamp(now, tz=timezone.utc)
    day = reset_day if 1 <= int(reset_day) <= 31 else DEFAULT_RESET_DAY
    start = _reset_at(current.year, current.month, day)
    if start > current:
        year, month = (current.year - 1, 12) if current.month == 1 else (current.year, current.month - 1)
        start = _reset_at(year, month, day)
    year, month = (start.year + 1, 1) if start.month == 12 else (start.year, start.month + 1)
    return start.timestamp(), _reset_at(year, month, day).timestamp()


def redact(text: str, *secrets: str) -> str:
    """Scrub key values and anything key-shaped from text we may keep or print."""
    out = text or ""
    for secret in secrets:
        if secret:
            out = out.replace(secret, "[redacted]")
    return _GOOGLE_KEY_SHAPE_RE.sub("[redacted]", out)


def classify_api_error(http_status: int | None, text: str) -> str | None:
    """Classify a Gemini API failure: depleted, free-tier, rate-limited, invalid-key, or None.

    ``depleted`` is Google's 402 for exhausted prepaid credits; it lasts until
    the key's reset day. ``free-tier`` is a project that has fallen back to the
    free tier with a quota limit of 0: no reset day fixes it, so it is kept
    apart from depletion.
    """
    body = text or ""
    if http_status == 402 or _DEPLETED_RE.search(body):
        return "depleted"
    quota_like = http_status == 429 or bool(_QUOTA_RE.search(body))
    if quota_like and _ZERO_LIMIT_RE.search(body):
        return "free-tier"
    if quota_like:
        return "rate-limited"
    # Text alone is enough: errors read back from OpenCode's history carry no status code.
    if _INVALID_KEY_RE.search(body) or http_status in (401, 403):
        return "invalid-key"
    return None


def _validated_usd(value: float, what: str) -> float:
    """Round to cents and refuse anything that is not a positive amount after rounding."""
    try:
        amount = float(value)
    except (TypeError, ValueError):
        raise GeminiCreditError(f"{what} must be a positive USD amount") from None
    if not math.isfinite(amount) or round(amount, 2) <= 0:
        raise GeminiCreditError(f"{what} must be a positive USD amount (at least $0.01)")
    return round(amount, 2)


def _row_usd(row: Mapping[str, Any], key: str, default: float) -> float:
    value = row.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        return default
    return float(value)


def _entry_progress(entry: Mapping[str, Any]) -> tuple[bool, float, int]:
    """How far along a ledger charge is: a finished message, then cost, then tokens.

    A scan can only ever see a message's counts grow, so a lower value is an older read.
    """
    tokens = sum(int(entry.get(k) or 0) for k in ("inputTokens", "cachedTokens", "outputTokens"))
    return bool(entry.get("final")), float(entry.get("costUsd") or 0.0), tokens


def read_key_file(path: Path) -> str:
    """Read one key from a key file (first non-comment line; ``NAME=value`` allowed)."""
    try:
        if not path.is_file():
            raise GeminiCreditError(f"Key file not found: {path}")
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise GeminiCreditError(f"Cannot read key file {path}: {exc.strerror or type(exc).__name__}") from None
    for line in raw.splitlines():
        val = line.strip()
        if not val or val.startswith("#"):
            continue
        if "=" in val:
            name, _, rest = val.partition("=")
            if name.strip().isidentifier():
                val = rest.strip().strip("\"'")
        if val:
            if not _KEY_VALUE_RE.match(val):
                raise GeminiCreditError(f"Key file {path} does not hold a plausible API key")
            return val
    raise GeminiCreditError(f"Key file {path} is empty")


def key_fingerprint(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def map_model_args(args: list[str], extra_models: set[str] | None = None) -> list[str]:
    """Rewrite ``google-ai-plan/<m>`` model flags to ``gemini-credits/<m>``.

    Only flags before a bare ``--`` are touched (after it comes prompt text).
    Every mapped model id is added to ``extra_models`` so the provider config
    can list it.
    """
    out: list[str] = []
    prefix = "google-ai-plan/"
    target = f"{CREDIT_PROVIDER_ID}/"

    def _map(val: str) -> str:
        if val.startswith(prefix) and len(val) > len(prefix):
            bare = val[len(prefix):]
            if extra_models is not None:
                extra_models.add(bare)
            return target + bare
        if val.startswith(target) and extra_models is not None:
            extra_models.add(val[len(target):])
        return val

    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            out.extend(args[i:])
            break
        if arg in ("--model", "-m") and i + 1 < len(args):
            out.extend([arg, _map(args[i + 1])])
            i += 2
            continue
        for flag in ("--model=", "-m="):
            if arg.startswith(flag):
                arg = flag + _map(arg[len(flag):])
                break
        out.append(arg)
        i += 1
    return out


def credit_opencode_config(models: Iterable[str] = (), *, default_model: str = DEFAULT_CREDIT_MODEL) -> dict[str, Any]:
    """Isolated OpenCode config for a credit key: one custom provider, key from env only."""
    names = list(dict.fromkeys([*CREDIT_MODELS, *models]))
    return {
        "$schema": "https://opencode.ai/config.json",
        "model": f"{CREDIT_PROVIDER_ID}/{default_model}",
        "enabled_providers": [CREDIT_PROVIDER_ID],
        "provider": {
            CREDIT_PROVIDER_ID: {
                "npm": "@ai-sdk/google",
                "name": CREDIT_PROVIDER_NAME,
                "options": {"apiKey": "{env:" + CREDIT_KEY_ENV + "}"},
                "models": {name: {} for name in names},
            }
        },
    }


def default_prober(key: str) -> tuple[int, str]:
    """One tiny generateContent call. The key goes in a header, never the URL."""
    import ssl
    import urllib.error
    import urllib.request

    body = json.dumps(
        {
            "contents": [{"parts": [{"text": "Reply with OK"}]}],
            "generationConfig": {"maxOutputTokens": PROBE_MAX_OUTPUT_TOKENS},
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{PROBE_MODEL}:generateContent",
        data=body,
        method="POST",
        headers={"Content-Type": "application/json", "x-goog-api-key": key},
    )
    try:
        import certifi  # type: ignore[import-not-found]

        ctx = ssl.create_default_context(cafile=certifi.where())
    except Exception:  # noqa: BLE001 - fall back to the system store
        ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=PROBE_TIMEOUT_S, context=ctx) as resp:
            return int(resp.status), resp.read(8192).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        try:
            text = exc.read(8192).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            text = ""
        return int(exc.code), text
    except Exception as exc:  # noqa: BLE001 - network trouble is a failed probe
        return 0, f"network error: {type(exc).__name__}"


# ----------------------------------------------------------------------
# Pool
# ----------------------------------------------------------------------


class GeminiCreditKeys:
    """Custody, ledgers, status, probing, and the fallback runner for credit keys."""

    def __init__(
        self,
        owner: OpenCodeUltraAccountSwitcher,
        *,
        prober: Prober | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._owner = owner
        self._prober = prober
        self._clock = clock

    # -- paths ---------------------------------------------------------

    @property
    def root(self) -> Path:
        return self._owner.backup_dir / "credit-keys"

    @property
    def registry_file(self) -> Path:
        return self.root / "keys.json"

    @property
    def keys_dir(self) -> Path:
        return self.root / "keys"

    @property
    def locks_dir(self) -> Path:
        return self.root / "locks"

    def key_path(self, key_id: str) -> Path:
        return self.keys_dir / f"{key_id}.key"

    def ledger_path(self, key_id: str) -> Path:
        return self.root / f"ledger-{key_id}.json"

    def state_path(self, key_id: str) -> Path:
        return self.root / f"state-{key_id}.json"

    def xdg_dir(self, key_id: str) -> Path:
        return self.root / "xdg" / key_id

    def live_lock_path(self, key_id: str) -> Path:
        return self.locks_dir / f"live-{key_id}.lock"

    # -- io ------------------------------------------------------------

    def _lock(self, name: str = ".lock") -> FileLock:
        from ccswap.opencode_ultra import _refuse_real_home_write

        self._owner._ensure_private_dir(self.root)
        path = self.root / name
        if path.is_symlink():
            raise GeminiCreditError("Credit-key lock path is unsafe")
        _refuse_real_home_write(path)
        fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        path.chmod(0o600)
        return FileLock(path, timeout=_LOCK_TIMEOUT_S)

    def _key_lock(self, key_id: str) -> FileLock:
        return self._lock(f".lock-{key_id}")

    def _read_json(self, path: Path, default: dict[str, Any]) -> dict[str, Any]:
        if not path.exists() and not path.is_symlink():
            return json.loads(json.dumps(default))
        return self._owner._read_json(path)

    def _write_json(self, path: Path, doc: dict[str, Any]) -> None:
        self._owner._write_json(path, doc)

    # -- registry ------------------------------------------------------

    def registry(self) -> dict[str, Any]:
        doc = self._read_json(self.registry_file, {"version": 1, "keys": {}})
        keys = doc.get("keys")
        if doc.get("version") != 1 or not isinstance(keys, dict):
            raise GeminiCreditError("Invalid credit-key registry")
        for key_id, row in keys.items():
            if not isinstance(key_id, str) or not _KEY_ID_RE.match(key_id) or not isinstance(row, dict):
                raise GeminiCreditError("Invalid credit-key registry")
        return doc

    def has_keys(self) -> bool:
        try:
            return bool(self.registry()["keys"])
        except Exception:  # noqa: BLE001 - a broken registry is "no usable keys"
            return False

    def ordered_ids(self, reg: Mapping[str, Any] | None = None) -> list[str]:
        keys = (reg or self.registry())["keys"]
        return sorted(keys, key=lambda k: (int(keys[k].get("number") or 0), k))

    def resolve(self, identifier: str, reg: Mapping[str, Any] | None = None) -> str:
        """Resolve ``a``, ``key:a``, or a key's display number (``101``) to a key id."""
        reg = reg or self.registry()
        keys = reg["keys"]
        ident = str(identifier).strip()
        if ident.lower().startswith("key:"):
            ident = ident[4:]
        if ident in keys:
            return ident
        if ident.isdigit():
            for key_id, row in keys.items():
                if str(row.get("number")) == ident:
                    return key_id
        raise GeminiCreditError(f"No Gemini API credit key matches {identifier!r}")

    def key_value(self, key_id: str) -> str:
        path = self.key_path(key_id)
        if path.is_symlink():
            raise GeminiCreditError(f"Credit key {key_id} custody file is unsafe")
        return read_key_file(path)

    def enroll(
        self,
        key_id: str,
        key_file: Path,
        *,
        reset_day: int | None = None,
        ceiling_usd: float | None = None,
        grant_usd: float | None = None,
        replace: bool = False,
        source: str = "manual",
    ) -> dict[str, Any]:
        """Copy a key from ``key_file`` into 0600 custody. Never takes the value itself.

        Settings left as None keep the existing key's values on ``replace`` and use the
        defaults for a new id, so rotating a key never loosens its limits.
        """
        key_id = key_id.strip().lower()
        if not _KEY_ID_RE.match(key_id):
            raise GeminiCreditError("Key id must be 1-16 chars of a-z, 0-9, _ (starting alphanumeric)")
        if key_id.isdigit():
            # Bare numbers always mean display numbers (``101``), so an id may not be one.
            raise GeminiCreditError("Key id cannot be all digits; bare numbers refer to display numbers")
        if reset_day is not None and not 1 <= int(reset_day) <= 31:
            raise GeminiCreditError("reset day must be 1-31")
        if ceiling_usd is not None:
            ceiling_usd = _validated_usd(ceiling_usd, "ceiling")
        if grant_usd is not None:
            grant_usd = _validated_usd(grant_usd, "grant")
        value = read_key_file(Path(key_file).expanduser())
        fp = key_fingerprint(value)
        with self._lock():
            reg = self.registry()
            keys = reg["keys"]
            for other_id, row in keys.items():
                if other_id != key_id and row.get("fingerprint") == fp:
                    raise GeminiCreditError(f"That key is already enrolled as credit key {other_id}")
            existing = keys.get(key_id)
            if existing is not None and not replace and existing.get("fingerprint") != fp:
                raise GeminiCreditError(f"Credit key {key_id} already exists; pass --replace to rotate it")
            if existing is not None and existing.get("fingerprint") != fp and self.is_live_locked(key_id):
                raise GeminiCreditError(f"Credit key {key_id} has an active live session; stop it before rotating")
            self._owner._ensure_private_dir(self.keys_dir)
            self._owner._write_text(self.key_path(key_id), value + "\n")
            number = (
                existing.get("number")
                if existing
                else max([int(r.get("number") or 0) for r in keys.values()] + [FIRST_KEY_NUMBER - 1]) + 1
            )
            row = dict(existing or {})
            new_enrollment = existing is None or existing.get("fingerprint") != fp
            row.update(
                {
                    "number": int(number),
                    "fingerprint": fp,
                    "resetDay": int(
                        reset_day if reset_day is not None else row.get("resetDay") or DEFAULT_RESET_DAY
                    ),
                    "ceilingUsd": (
                        ceiling_usd if ceiling_usd is not None else _row_usd(row, "ceilingUsd", DEFAULT_CEILING_USD)
                    ),
                    "grantUsd": (
                        grant_usd if grant_usd is not None else _row_usd(row, "grantUsd", DEFAULT_GRANT_USD)
                    ),
                    "disabled": bool(row.get("disabled", False)),
                    "added": row.get("added") or _iso(self._clock()),
                    "source": row.get("source") or source,
                }
            )
            if new_enrollment:
                # Status evidence (state and harvested history) older than this belongs to a
                # previous credential under the same id and is ignored. Spend stays in the ledger.
                row["enrolledAt"] = _iso(self._clock())
            keys[key_id] = row
            self._write_json(self.registry_file, reg)
        if existing is not None and existing.get("fingerprint") != fp:
            # A rotated key starts with no evidence; the old key's verdicts do not carry over.
            with self._key_lock(key_id):
                self._write_json(self.state_path(key_id), {})
        return {"id": key_id, "number": int(number), "created": existing is None}

    def update_settings(
        self,
        key_id: str,
        *,
        reset_day: int | None = None,
        ceiling_usd: float | None = None,
        grant_usd: float | None = None,
        disabled: bool | None = None,
    ) -> dict[str, Any]:
        with self._lock():
            reg = self.registry()
            key_id = self.resolve(key_id, reg)
            row = reg["keys"][key_id]
            if reset_day is not None:
                if not 1 <= int(reset_day) <= 31:
                    raise GeminiCreditError("reset day must be 1-31")
                row["resetDay"] = int(reset_day)
            if ceiling_usd is not None:
                row["ceilingUsd"] = _validated_usd(ceiling_usd, "ceiling")
            if grant_usd is not None:
                row["grantUsd"] = _validated_usd(grant_usd, "grant")
            if disabled is not None:
                row["disabled"] = bool(disabled)
            self._write_json(self.registry_file, reg)
            return {"id": key_id, **{k: v for k, v in row.items() if k != "fingerprint"}}

    def remove(self, key_id: str) -> str:
        from ccswap.opencode_ultra import _refuse_real_home_write

        with self._lock():
            reg = self.registry()
            key_id = self.resolve(key_id, reg)
            if self.is_live_locked(key_id):
                raise GeminiCreditError(f"Credit key {key_id} has an active live session; stop it first")
            reg["keys"].pop(key_id)
            self._write_json(self.registry_file, reg)
            path = self.key_path(key_id)
            if path.exists() or path.is_symlink():
                _refuse_real_home_write(path)
                path.unlink(missing_ok=True)
        # The ledger and state are kept on purpose: spend history outlives a key.
        return key_id

    # -- ledger --------------------------------------------------------

    def read_ledger(self, key_id: str) -> dict[str, Any]:
        doc = self._read_json(self.ledger_path(key_id), {"version": 1, "entries": []})
        if doc.get("version") != 1 or not isinstance(doc.get("entries"), list):
            raise GeminiCreditError(f"Invalid spend ledger for credit key {key_id}")
        return doc

    def add_entries(
        self,
        key_id: str,
        entries: Iterable[Mapping[str, Any]],
        *,
        replace_ids: Iterable[str] = (),
        upsert: bool = False,
    ) -> int:
        """Append ledger entries deduplicated by ``id``.

        ``replace_ids`` (or every id, with ``upsert``) overwrite an existing
        entry when the new one is further along, so a message whose token counts
        grow after the first scan is charged at its final cost. A charge never
        moves backward: a scan that read a message before it finished cannot
        overwrite the final charge another scan already saved.
        """
        replace = set(replace_ids)
        changed = False
        with self._key_lock(key_id):
            doc = self.read_ledger(key_id)
            by_id: dict[str, int] = {}
            for idx, e in enumerate(doc["entries"]):
                if isinstance(e, dict) and isinstance(e.get("id"), str):
                    by_id[e["id"]] = idx
            added = 0
            for raw in entries:
                entry = self._clean_entry(raw)
                if entry is None:
                    continue
                if entry["id"] in by_id:
                    idx = by_id[entry["id"]]
                    old = doc["entries"][idx]
                    if (upsert or entry["id"] in replace) and _entry_progress(entry) > _entry_progress(old):
                        doc["entries"][idx] = entry
                        changed = True
                    continue
                by_id[entry["id"]] = len(doc["entries"])
                doc["entries"].append(entry)
                added += 1
            cutoff = self._clock() - _LEDGER_KEEP_DAYS * 86400
            doc["entries"] = [
                e for e in doc["entries"] if isinstance(e, dict) and (_parse_iso(e.get("at")) or 0) >= cutoff
            ]
            if added or changed:
                self._write_json(self.ledger_path(key_id), doc)
            return added

    @staticmethod
    def _clean_entry(raw: Mapping[str, Any]) -> dict[str, Any] | None:
        if not isinstance(raw, Mapping):
            return None
        entry_id = raw.get("id")
        at_ts = _parse_iso(raw.get("at"))
        cost = raw.get("costUsd")
        if not isinstance(entry_id, str) or not entry_id or at_ts is None:
            return None
        if isinstance(cost, bool) or not isinstance(cost, (int, float)) or not math.isfinite(cost) or cost < 0:
            return None

        def _n(key: str) -> int:
            val = raw.get(key)
            return int(val) if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0 else 0

        out = {
            "id": entry_id[:120],
            "at": _iso(at_ts),
            "model": str(raw.get("model") or "")[:80],
            "inputTokens": _n("inputTokens"),
            "cachedTokens": _n("cachedTokens"),
            "outputTokens": _n("outputTokens"),
            "costUsd": round(float(cost), 6),
            "source": str(raw.get("source") or "manual")[:40],
        }
        if raw.get("estimated"):
            out["estimated"] = True
        if raw.get("final"):
            out["final"] = True
        return out

    def cycle_spend(self, key_id: str, row: Mapping[str, Any], now: float) -> dict[str, Any]:
        start, nxt = billing_cycle(now, int(row.get("resetDay") or DEFAULT_RESET_DAY))
        spent = 0.0
        count = 0
        for e in self.read_ledger(key_id)["entries"]:
            ts = _parse_iso(e.get("at")) if isinstance(e, dict) else None
            if ts is None or not (start <= ts < nxt):
                continue
            spent += float(e.get("costUsd") or 0.0)
            count += 1
        return {"cycleStart": _iso(start), "resetsAt": _iso(nxt), "spentUsd": round(spent, 4), "entries": count}

    def record_spend(
        self,
        key_id: str,
        *,
        model: str,
        input_tokens: int = 0,
        cached_tokens: int = 0,
        output_tokens: int = 0,
        cost_usd: float | None = None,
        entry_id: str | None = None,
        at: str | None = None,
        source: str = "external",
    ) -> dict[str, Any]:
        """Record spend made outside ccswap (e.g. another tool that uses the same key)."""
        from ccswap.opencode_ultra import _price_tokens

        key_id = self.resolve(key_id)
        at_ts = _parse_iso(at) if at else self._clock()
        if at_ts is None:
            raise GeminiCreditError(f"Invalid --at timestamp: {at!r}")
        if cost_usd is not None:
            try:
                cost_usd = float(cost_usd)
            except (TypeError, ValueError):
                raise GeminiCreditError("cost must be a positive USD amount") from None
            if not math.isfinite(cost_usd) or cost_usd <= 0:
                raise GeminiCreditError("cost must be a positive USD amount")
        else:
            cost_usd = _price_tokens(
                model,
                {
                    "input": max(0, input_tokens - cached_tokens),
                    "output": output_tokens,
                    "cache": {"read": cached_tokens},
                },
            )
        # Each call is its own charge unless the caller passes an id to deduplicate on.
        eid = entry_id or f"ext:{uuid.uuid4().hex}"
        added = self.add_entries(
            key_id,
            [
                {
                    "id": eid,
                    "at": _iso(at_ts),
                    "model": model,
                    "inputTokens": input_tokens,
                    "cachedTokens": cached_tokens,
                    "outputTokens": output_tokens,
                    "costUsd": cost_usd,
                    "source": source,
                }
            ],
        )
        return {"id": key_id, "entryId": eid, "added": added, "costUsd": round(float(cost_usd), 6)}

    # -- state ---------------------------------------------------------

    def _enrolled_at(self, key_id: str) -> float | None:
        try:
            row = self.registry()["keys"].get(key_id) or {}
        except Exception:  # noqa: BLE001 - no registry means no enrollment scope
            return None
        return _parse_iso(row.get("enrolledAt"))

    def read_state(self, key_id: str) -> dict[str, Any]:
        """Status evidence for the key's current enrollment only."""
        try:
            state = self._read_json(self.state_path(key_id), {})
        except Exception:  # noqa: BLE001 - corrupt state reads as no evidence
            return {}
        epoch = self._enrolled_at(key_id)
        if epoch is None:
            return state
        for stamp, related in _EVIDENCE_FIELDS.items():
            ts = _parse_iso(state.get(stamp))
            if ts is not None and ts < epoch:
                for field in (stamp, *related):
                    state.pop(field, None)
        return state

    def _update_state(self, key_id: str, updates: Mapping[str, Any]) -> dict[str, Any]:
        with self._key_lock(key_id):
            state = self.read_state(key_id)
            state.update(updates)
            state = {k: v for k, v in state.items() if v is not None}
            self._write_json(self.state_path(key_id), state)
            return state

    def mark(self, key_id: str, kind: str, *, at: float | None = None, message: str | None = None) -> dict[str, Any]:
        """Apply evidence: ``ok``, ``depleted``, ``free-tier`` or ``invalid-key``."""
        reg = self.registry()
        key_id = self.resolve(key_id, reg)
        row = reg["keys"][key_id]
        when = self._clock() if at is None else at
        msg = redact(message or "")[:300] or None
        if kind == "ok":
            stamp, updates = "okAt", {"okAt": _iso(when)}
        elif kind == "depleted":
            _, nxt = billing_cycle(when, int(row.get("resetDay") or DEFAULT_RESET_DAY))
            stamp = "depletedAt"
            updates = {"depletedAt": _iso(when), "depletedUntil": _iso(nxt), "depletedMessage": msg}
        elif kind == "free-tier":
            stamp, updates = "freeTierAt", {"freeTierAt": _iso(when), "freeTierMessage": msg}
        elif kind == "invalid-key":
            stamp, updates = "invalidKeyAt", {"invalidKeyAt": _iso(when), "invalidKeyMessage": msg}
        else:
            raise GeminiCreditError(f"Unknown evidence kind {kind!r}")
        with self._key_lock(key_id):
            # Compare under the key lock: a report that arrives late must not replace
            # newer evidence of the same kind, or an older failure could fall behind a
            # success and put the key back into rotation.
            state = self.read_state(key_id)
            prior = _parse_iso(state.get(stamp))
            if prior is not None and prior >= when:
                return state
            state.update(updates)
            state = {k: v for k, v in state.items() if v is not None}
            self._write_json(self.state_path(key_id), state)
            return state

    @staticmethod
    def _status_from(state: Mapping[str, Any], spent: float, ceiling: float, now: float) -> tuple[str, str | None]:
        ok_at = _parse_iso(state.get("okAt"))
        depleted_at = _parse_iso(state.get("depletedAt"))
        depleted_until = _parse_iso(state.get("depletedUntil"))
        free_at = _parse_iso(state.get("freeTierAt"))
        invalid_at = _parse_iso(state.get("invalidKeyAt"))
        active: list[tuple[float, str, str | None]] = []
        if invalid_at is not None and not (ok_at is not None and ok_at > invalid_at):
            active.append((invalid_at, STATUS_INVALID, state.get("invalidKeyMessage")))
        if depleted_at is not None:
            # Out until the reset day has passed AND a success came after it.
            recovered = (
                depleted_until is not None
                and now >= depleted_until
                and ok_at is not None
                and ok_at >= depleted_until
            )
            if not recovered and not (ok_at is not None and ok_at > depleted_at and depleted_until is None):
                active.append((depleted_at, STATUS_DEPLETED, state.get("depletedUntil")))
        if free_at is not None and not (ok_at is not None and ok_at > free_at):
            active.append((free_at, STATUS_FREE_TIER, state.get("freeTierMessage")))
        if active:
            active.sort()
            _, status, detail = active[-1]
            return status, detail
        if spent >= ceiling:
            return STATUS_CEILING, None
        if ok_at is not None:
            return STATUS_OK, None
        return STATUS_UNKNOWN, None

    def probe_due(self, key_id: str, *, now: float | None = None) -> bool:
        now = self._clock() if now is None else now
        reg = self.registry()
        row = reg["keys"][key_id]
        if row.get("disabled"):
            return False
        state = self.read_state(key_id)
        last = _parse_iso(state.get("lastProbeAt"))
        if last is not None and now - last < PROBE_INTERVAL_S:
            return False
        try:
            spent = self.cycle_spend(key_id, row, now)["spentUsd"]
        except Exception:  # noqa: BLE001 - an unreadable ledger is not something a probe fixes
            return False
        status, _ = self._status_from(state, spent, _row_usd(row, "ceilingUsd", DEFAULT_CEILING_USD), now)
        if status == STATUS_DEPLETED:
            until = _parse_iso(state.get("depletedUntil"))
            return until is not None and now >= until
        return status in (STATUS_UNKNOWN, STATUS_FREE_TIER, STATUS_INVALID)

    def probe(self, key_id: str, *, force: bool = False) -> dict[str, Any]:
        """Probe one key, at most once per 6h unless ``force`` (manual CLI use)."""
        reg = self.registry()
        key_id = self.resolve(key_id, reg)
        now = self._clock()
        with self._key_lock(key_id):
            state = self.read_state(key_id)
            last = _parse_iso(state.get("lastProbeAt"))
            if not force and not self.probe_due(key_id, now=now):
                return {
                    "id": key_id,
                    "probed": False,
                    "reason": "not due" if last is None or now - last >= PROBE_INTERVAL_S else "rate limited (6h)",
                    "nextProbeAt": _iso(last + PROBE_INTERVAL_S) if last is not None else None,
                }
            state["lastProbeAt"] = _iso(now)
            self._write_json(self.state_path(key_id), state)
        key = self.key_value(key_id)
        prober = self._prober or default_prober
        try:
            code, text = prober(key)
        except Exception as exc:  # noqa: BLE001
            code, text = 0, f"probe failed: {type(exc).__name__}"
        text = redact(text or "", key)
        kind = "ok" if code == 200 else classify_api_error(code, text)
        updates: dict[str, Any] = {"lastProbeStatus": int(code), "lastProbeResult": kind or "error"}
        if kind == "ok":
            with self._key_lock(key_id):
                state = self.read_state(key_id)
                state.update(updates)
                prior_ok = _parse_iso(state.get("okAt")) or 0.0
                state["okAt"] = _iso(max(prior_ok, now))
                # Only clear failures recorded before this probe started; a failure a live
                # session recorded while the probe was in flight is newer evidence and stays.
                for stamp in ("depletedAt", "freeTierAt", "invalidKeyAt"):
                    ts = _parse_iso(state.get(stamp))
                    if ts is not None and ts <= now:
                        for field in (stamp, *_EVIDENCE_FIELDS[stamp]):
                            state.pop(field, None)
                self._write_json(self.state_path(key_id), state)
            self._record_probe_usage(key_id, text, now)
        else:
            self._update_state(key_id, updates)
            if kind in ("depleted", "free-tier", "invalid-key"):
                self.mark(key_id, kind, at=now, message=_error_message(text))
        return {"id": key_id, "probed": True, "httpStatus": int(code), "result": kind or "error"}

    def _record_probe_usage(self, key_id: str, text: str, now: float) -> None:
        from ccswap.opencode_ultra import _price_tokens

        try:
            meta = json.loads(text).get("usageMetadata") or {}
        except (ValueError, AttributeError):
            meta = {}
        inp = int(meta.get("promptTokenCount") or 0)
        out = int(meta.get("candidatesTokenCount") or 0) + int(meta.get("thoughtsTokenCount") or 0)
        cost = _price_tokens(PROBE_MODEL, {"input": inp, "output": out})
        with contextlib.suppress(Exception):
            self.add_entries(
                key_id,
                [
                    {
                        "id": f"probe:{int(now)}",
                        "at": _iso(now),
                        "model": PROBE_MODEL,
                        "inputTokens": inp,
                        "outputTokens": out,
                        "costUsd": cost,
                        "source": "probe",
                    }
                ],
            )

    # -- harvest (shares the Ultra scanner) -----------------------------

    def harvest(self, key_id: str, *, now: float | None = None) -> dict[str, Any]:
        """Fold the key's isolated OpenCode history into its ledger and status evidence."""
        from ccswap.opencode_ultra import _price_tokens

        now = self._clock() if now is None else now
        reg = self.registry()
        row = reg["keys"][key_id]
        start, _ = billing_cycle(now, int(row.get("resetDay") or DEFAULT_RESET_DAY))
        db_path = self.xdg_dir(key_id) / "data" / "opencode" / "opencode.db"
        # Look back past the cycle start so a request created before the reset and
        # finished after it is still read. A message is dated by its completion time,
        # so its final charge lands in the cycle it completed in; the entry id is the
        # message id, so a partial charge saved earlier is moved, not counted twice.
        scan = self._owner._scan_db_messages(
            db_path, since_s=start - HARVEST_LOOKBACK_S, provider_ids=(CREDIT_PROVIDER_ID,)
        )
        if scan.get("scan_failed"):
            raise GeminiCreditError(f"Cannot read OpenCode history for credit key {key_id}")
        if not db_path.is_file() or db_path.is_symlink():
            # The scanner reads a missing database as an empty history. That is right for a
            # key that has never run, but once this cycle's ledger holds OpenCode usage the
            # history has gone missing, and spend made since then cannot be counted.
            if db_path.is_symlink() or self._has_recent_opencode_usage(key_id, start):
                raise GeminiCreditError(f"OpenCode history for credit key {key_id} is missing or unsafe")
        entries = []
        for mid, msg in scan["messages"].items():
            if msg["ts_s"] < start and msg.get("final"):
                # Finished in an earlier cycle; earlier harvests already charged it.
                continue
            tokens = msg.get("tokens") if isinstance(msg.get("tokens"), Mapping) else {}
            cache = tokens.get("cache") if isinstance(tokens.get("cache"), Mapping) else {}
            cost = _price_tokens(msg.get("model") or "", tokens)
            if cost <= 0 and msg.get("is_error"):
                continue
            entries.append(
                {
                    "id": f"oc:{mid}",
                    "at": _iso(msg["ts_s"]),
                    "model": msg.get("model") or "",
                    "inputTokens": int(tokens.get("input") or 0),
                    "cachedTokens": int(cache.get("read") or 0),
                    "outputTokens": int(tokens.get("output") or 0) + int(tokens.get("reasoning") or 0),
                    "costUsd": cost,
                    "source": "opencode",
                    "final": bool(msg.get("final")),
                }
            )
        # Upsert: a message scanned mid-stream is charged again once its final counts land.
        added = self.add_entries(key_id, entries, upsert=True) if entries else 0
        # Spend from every message counts, but only this enrollment's turns say anything
        # about whether the current credential works.
        epoch = _parse_iso(row.get("enrolledAt"))
        success_ts = scan.get("latest_success_ts")
        if success_ts is not None and (success_ts < start or (epoch is not None and success_ts < epoch)):
            success_ts = None
        if success_ts is not None:
            # mark compares with the saved okAt under the key lock, so an older scan cannot
            # move okAt backward past a newer success and revive a cleared failure.
            self.mark(key_id, "ok", at=success_ts)
        # Look at every error after the last success, newest first, and act on the
        # newest one that says something about the key. A timeout after a 402
        # must not hide the 402.
        markers = {"depleted": "depletedAt", "free-tier": "freeTierAt", "invalid-key": "invalidKeyAt"}
        for err_ts, err_msg in sorted(scan.get("errors") or (), reverse=True):
            if success_ts is not None and err_ts <= success_ts:
                break
            if err_ts < start or (epoch is not None and err_ts < epoch):
                break
            kind = classify_api_error(None, err_msg)
            if kind not in markers:
                continue
            state = self.read_state(key_id)
            newest_known = max(_parse_iso(state.get(markers[kind])) or 0.0, _parse_iso(state.get("okAt")) or 0.0)
            if newest_known < err_ts:
                self.mark(key_id, kind, at=err_ts, message=err_msg)
            break
        return {"id": key_id, "added": added}

    def _has_recent_opencode_usage(self, key_id: str, cycle_start: float) -> bool:
        """True when the ledger holds OpenCode usage from this cycle (or its lookback)."""
        cutoff = cycle_start - HARVEST_LOOKBACK_S
        for e in self.read_ledger(key_id)["entries"]:
            if not isinstance(e, dict) or not str(e.get("id") or "").startswith("oc:"):
                continue
            if (_parse_iso(e.get("at")) or 0.0) >= cutoff:
                return True
        return False

    # -- status --------------------------------------------------------

    def is_live_locked(self, key_id: str) -> bool:
        path = self.live_lock_path(key_id)
        if fcntl is None or not path.exists() or path.is_symlink():
            return False
        try:
            fd = os.open(path, os.O_RDONLY)
        except OSError:
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        except OSError:
            return True
        finally:
            os.close(fd)

    def key_status(self, key_id: str, *, now: float | None = None, harvest: bool = True) -> dict[str, Any]:
        now = self._clock() if now is None else now
        reg = self.registry()
        row = reg["keys"][key_id]
        ledger_error = None
        harvest_error = None
        if harvest:
            try:
                self.harvest(key_id, now=now)
            except Exception as exc:  # noqa: BLE001 - uncounted spend fails closed below
                harvest_error = redact(str(exc))[:300] or type(exc).__name__
        try:
            spend = self.cycle_spend(key_id, row, now)
        except Exception as exc:  # noqa: BLE001 - a broken ledger fails closed
            ledger_error = str(exc)
            start, nxt = billing_cycle(now, int(row.get("resetDay") or DEFAULT_RESET_DAY))
            spend = {"cycleStart": _iso(start), "resetsAt": _iso(nxt), "spentUsd": None, "entries": 0}
        ceiling = _row_usd(row, "ceilingUsd", DEFAULT_CEILING_USD)
        state = self.read_state(key_id)
        spent = spend["spentUsd"]
        if spent is None:
            status, detail = STATUS_SPEND_UNKNOWN, "ledger unreadable"
            spent_val = ceiling
        elif harvest_error is not None:
            # New spend could not be counted, so the ledger total cannot be trusted.
            status, detail = STATUS_SPEND_UNKNOWN, f"spend could not be harvested: {harvest_error}"
            spent_val = spent
        else:
            status, detail = self._status_from(state, spent, ceiling, now)
            spent_val = spent
        last_probe = _parse_iso(state.get("lastProbeAt"))
        out = {
            "id": key_id,
            "number": int(row.get("number") or 0),
            "label": f"Gemini API key {key_id}",
            "status": status,
            "statusDetail": detail,
            "usable": status == STATUS_OK and not row.get("disabled") and ceiling - spent_val >= MIN_HEADROOM_USD,
            "disabled": bool(row.get("disabled")),
            "resetDay": int(row.get("resetDay") or DEFAULT_RESET_DAY),
            "ceilingUsd": round(ceiling, 2),
            "grantUsd": round(_row_usd(row, "grantUsd", DEFAULT_GRANT_USD), 2),
            "cycleStart": spend["cycleStart"],
            "resetsAt": spend["resetsAt"],
            "spentUsd": spend["spentUsd"],
            "remainingUsd": round(max(0.0, ceiling - spent_val), 4),
            "pct": round(min(100.0, max(0.0, spent_val / ceiling * 100.0)), 1) if ceiling > 0 else 100.0,
            "ledgerEntries": spend["entries"],
            "depletedAt": state.get("depletedAt"),
            "depletedUntil": state.get("depletedUntil"),
            "freeTierAt": state.get("freeTierAt"),
            "invalidKeyAt": state.get("invalidKeyAt"),
            "okAt": state.get("okAt"),
            "lastProbeAt": state.get("lastProbeAt"),
            "lastProbeStatus": state.get("lastProbeStatus"),
            "lastProbeResult": state.get("lastProbeResult"),
            "nextProbeAt": _iso(last_probe + PROBE_INTERVAL_S) if last_probe is not None else None,
            "liveSession": self.is_live_locked(key_id),
            "source": row.get("source"),
        }
        if ledger_error:
            out["ledgerError"] = ledger_error
        if harvest_error:
            out["harvestError"] = harvest_error
        return out

    def list_status(self, *, now: float | None = None, harvest: bool = True) -> list[dict[str, Any]]:
        if not self.registry_file.exists():
            return []
        reg = self.registry()
        return [self.key_status(k, now=now, harvest=harvest) for k in self.ordered_ids(reg)]

    def pick(self, *, probe: bool = True) -> tuple[str | None, list[str]]:
        """First usable key by number; probes keys whose status is due for a recheck."""
        if not self.registry_file.exists():
            return None, []
        reasons: list[str] = []
        reg = self.registry()
        for key_id in self.ordered_ids(reg):
            if reg["keys"][key_id].get("disabled"):
                reasons.append(f"credit key {key_id} is disabled")
                continue
            row = self.key_status(key_id)
            if probe and row["status"] in PROBE_RECOVERABLE_STATUSES and self.probe_due(key_id):
                self.probe(key_id)
                row = self.key_status(key_id, harvest=False)
            if row["usable"]:
                return key_id, reasons
            if row["status"] == STATUS_OK:
                reasons.append(f"credit key {key_id} has under ${MIN_HEADROOM_USD:.2f} left under its ceiling")
            else:
                until = row.get("depletedUntil") if row["status"] == STATUS_DEPLETED else None
                reasons.append(f"credit key {key_id} is {row['status']}" + (f" until {until}" if until else ""))
        return None, reasons

    # -- runner --------------------------------------------------------

    def prepare_xdg(self, key_id: str, models: Iterable[str]) -> Path:
        root = self.xdg_dir(key_id)
        for rel in ("data/opencode", "config/opencode", "cache", "state"):
            self._owner._ensure_private_dir(root / rel)
        self._write_json(root / "config" / "opencode" / "opencode.json", credit_opencode_config(models))
        return root

    def build_env(self, key_id: str, xdg_root: Path, base_env: Mapping[str, str] | None = None) -> dict[str, str]:
        from ccswap.opencode_ultra import build_isolated_env

        # Inherited inline config could add providers or override the credit-only config.
        env = build_isolated_env(xdg_root, base_env, strip_all_config_content=True)
        # Only the isolated provider may see a key, and only this one.
        for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENERATIVE_AI_API_KEY"):
            env.pop(name, None)
        env[CREDIT_KEY_ENV] = self.key_value(key_id)
        return env

    def run(self, key_id: str, opencode_bin: str, opencode_args: list[str], *, quiet: bool = False) -> int:
        """Run OpenCode on a credit key under a spend watchdog; returns the exit code.

        Unlike the Ultra path this does not ``exec``: ccswap stays as the parent
        so it can stop the session when the key reaches its ceiling or Google
        answers 402. Signals are forwarded to the child.
        """
        from ccswap.opencode_ultra import _refuse_real_home_write

        if fcntl is None:
            raise GeminiCreditError("Credit keys cannot run OpenCode on this platform (needs macOS or Linux)")
        extra: set[str] = set()
        args = map_model_args(list(opencode_args), extra)

        self._owner._ensure_private_dir(self.locks_dir)
        lock_path = self.live_lock_path(key_id)
        _refuse_real_home_write(lock_path)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            os.fchmod(fd, 0o600)
            # Take the live lock and recheck the key under the registry lock before reading the
            # secret, so a concurrent `keys remove` either finishes first (and we refuse) or sees
            # the live session and refuses itself.
            with self._lock():
                fcntl.flock(fd, fcntl.LOCK_SH)
                row = self.registry()["keys"].get(key_id)
                if row is None:
                    raise GeminiCreditError(f"Credit key {key_id} is no longer enrolled")
                if row.get("disabled"):
                    raise GeminiCreditError(f"Credit key {key_id} is disabled")
                # Recheck usability here: the caller's check ran before this lock, so the key
                # may have been rotated (a replacement starts as unknown) or used up since.
                # Under the registry lock the status, the custody file and the secret read
                # below all belong to the same key.
                current = self.key_status(key_id)
                if not current["usable"]:
                    if current["status"] == STATUS_OK:
                        raise GeminiCreditError(
                            f"Credit key {key_id} has ${current['remainingUsd']:.2f} left under its ceiling"
                        )
                    raise GeminiCreditError(f"Credit key {key_id} is {current['status']}")
                xdg_root = self.prepare_xdg(key_id, sorted(extra))
                env = self.build_env(key_id, xdg_root)
            if not quiet and sys.stderr.isatty():
                print(f"ccswap opencode-ultra run: Gemini API credit key {key_id}", file=sys.stderr)
            child = subprocess.Popen([opencode_bin, *args], env=env, close_fds=True)
            del env
            return self._watch(key_id, child)
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(fd)

    def _watch(self, key_id: str, child: subprocess.Popen) -> int:
        forwarded = {"sig": None}

        def _forward(signum, _frame):
            forwarded["sig"] = signum
            with contextlib.suppress(ProcessLookupError, OSError):
                child.send_signal(signum)

        previous = {}
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            with contextlib.suppress(ValueError, OSError):
                previous[sig] = signal.signal(sig, _forward)
        try:
            return self._watch_loop(key_id, child)
        finally:
            for sig, handler in previous.items():
                with contextlib.suppress(ValueError, OSError, TypeError):
                    signal.signal(sig, handler)
            if child.poll() is not None:
                # Fold in what the session spent since the last check (or all of it, for a
                # run shorter than one interval) while the live lock is still held.
                with contextlib.suppress(Exception):
                    self.harvest(key_id)

    def _watch_loop(self, key_id: str, child: subprocess.Popen) -> int:
        status_failures = 0
        while True:
            try:
                return child.wait(timeout=WATCH_INTERVAL_S)
            except subprocess.TimeoutExpired:
                pass
            try:
                row = self.key_status(key_id)
            except Exception:  # noqa: BLE001 - counted below; the ceiling cannot be enforced blind
                status_failures += 1
                if status_failures >= WATCH_MAX_STATUS_FAILURES:
                    print(
                        f"ccswap opencode-ultra run: stopping, cannot read the status of credit key {key_id}",
                        file=sys.stderr,
                    )
                    self._stop(child)
                    return 3
                continue
            status_failures = 0
            if row["status"] in UNAVAILABLE_STATUSES:
                print(
                    f"ccswap opencode-ultra run: stopping, credit key {key_id} is {row['status']}"
                    f" (spent ${row['spentUsd'] or 0:.2f} of ${row['ceilingUsd']:.2f} ceiling)",
                    file=sys.stderr,
                )
                self._stop(child)
                return 3

    @staticmethod
    def _stop(child: subprocess.Popen) -> None:
        with contextlib.suppress(ProcessLookupError, OSError):
            child.terminate()
        try:
            child.wait(timeout=WATCH_KILL_GRACE_S)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError, OSError):
                child.kill()
            child.wait()


def _error_message(text: str) -> str:
    try:
        doc = json.loads(text)
    except ValueError:
        return text[:300]
    err = doc.get("error") if isinstance(doc, dict) else None
    if isinstance(err, dict):
        msg = err.get("message")
        status = err.get("status")
        parts = [str(p) for p in (status, msg) if p]
        if parts:
            return ": ".join(parts)[:300]
    return text[:300]
