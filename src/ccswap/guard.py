"""Local loopback HTTP proxy that blocks Anthropic Extra Usage overages.

Point Claude Code at ``ANTHROPIC_BASE_URL=http://127.0.0.1:8318`` (via
``ccswap guard serve`` or ``ccswap guard install``). Every request is streamed
transparently to ``https://api.anthropic.com`` with zero buffering for SSE.
Response headers are inspected in real time for ``anthropic-ratelimit-unified-*``
signals; the moment an account enters active paid extra usage or (when overage
is enabled) crosses ``guard.blockThreshold`` (default 98%), subsequent
``POST /v1/messages`` calls for that account are short-circuited locally with a
synthetic HTTP 429 ``rate_limit_error`` until the reported reset window elapses.

Security properties:
- Refuses to bind to any non-loopback address.
- Maps each request's auth token to its managed ccswap account and refuses
  message requests whose OAuth token cannot be mapped to an account. Unmapped
  API keys are forwarded unchanged: they bill an API org, not extra usage.
- Keys state by a non-reversible truncated SHA-256 hash of the account identity;
  raw tokens and email addresses are never logged or written to disk.
- Only blocks ``POST /v1/messages`` for a tripped account; other accounts and
  non-message endpoints (such as usage checks) remain unaffected.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import ipaddress
import json
import logging
import math
import os
import re
import ssl
import sys
import threading
import time
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from ccswap import hub, oauth, paths, poll_policy, session
from ccswap.credentials import KEYCHAIN_RECHECK_COOLDOWN_S, CredentialStore, looks_like_api_key
from ccswap.exceptions import CredentialReadError
from ccswap.fsutil import atomic_write_text
from ccswap.models import Platform
from ccswap.settings import GuardSettings, load_credential_settings, load_guard_settings

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8318
DEFAULT_UPSTREAM = "https://api.anthropic.com"
_DEFAULT_RESET_FALLBACK_S = 300.0
_STREAM_CHUNK_BYTES = 8192
_UPSTREAM_TIMEOUT_S = 300.0
MISS_RESCAN_S = 10.0
_STORE_RETRY_DELAY_S = 0.3
_STORE_RETRY_AFTER_S = 2
_HOP_BY_HOP = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
})

_logger = logging.getLogger(__name__)


def is_loopback(host: str) -> bool:
    """True only for literal loopback addresses or ``localhost``."""
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def format_host_port(host: str, port: int) -> str:
    """Format ``host:port``, bracketing IPv6 addresses as ``[host]:port``."""
    bare = host.strip("[]")
    if ":" in bare:
        return f"[{bare}]:{port}"
    return f"{bare}:{port}"


def format_url(host: str, port: int) -> str:
    """Format the HTTP base URL for the guard proxy, bracketing IPv6 hosts."""
    return f"http://{format_host_port(host, port)}"


def _is_guard_url(url: str, host: str, port: int) -> bool:
    """True if ``url`` already points at this guard listener."""
    parsed = urlsplit(url.strip())
    if parsed.scheme.lower() != "http":
        return False
    try:
        url_port = parsed.port or 80
    except ValueError:  # a malformed port is never this guard
        return False
    if url_port != port:
        return False
    if parsed.path.rstrip("/") or parsed.query or parsed.fragment:
        return False
    uhost = (parsed.hostname or "").lower()
    ghost = host.strip("[]").lower()
    if uhost == ghost:
        return True
    if "localhost" in (uhost, ghost) and is_loopback(uhost) and is_loopback(ghost):
        return True
    return False


def _managed_settings_path() -> Path:
    """Claude Code's file-based managed settings for this OS."""
    if os.name == "nt":
        return Path(r"C:\Program Files\ClaudeCode\managed-settings.json")
    if sys.platform == "darwin":
        return Path("/Library/Application Support/ClaudeCode/managed-settings.json")
    return Path("/etc/claude-code/managed-settings.json")


def _settings_base_urls(claude_config_home: Path | None = None) -> list[tuple[str, str]]:
    """``(source, url)`` for each Claude Code settings file that sets ``env.ANTHROPIC_BASE_URL``.

    In precedence order, lowest first: user ``settings.json`` and
    ``settings.local.json``, the current directory's project settings, then
    managed settings. The last entry is the one Claude Code uses.
    """
    config_home = claude_config_home or paths.get_claude_config_home()
    project = Path.cwd() / ".claude"
    # shortcut: only the current directory's project settings, since the guard can't
    # know every project Claude Code runs in; and managed-settings.d/ isn't read.
    candidates = [config_home / "settings.json", config_home / "settings.local.json"]
    if project.resolve() != config_home.resolve():
        candidates += [project / "settings.json", project / "settings.local.json"]
    candidates.append(_managed_settings_path())
    found: list[tuple[str, str]] = []
    for cfg_path in candidates:
        try:
            raw = cfg_path.read_text(encoding="utf-8")
        except OSError:
            continue
        if not raw.strip():
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue
        cfg_env = data.get("env")
        if not isinstance(cfg_env, dict):
            continue
        cfg_url = cfg_env.get("ANTHROPIC_BASE_URL")
        if isinstance(cfg_url, str) and cfg_url.strip():
            found.append((f"{cfg_path} (env.ANTHROPIC_BASE_URL)", cfg_url.strip()))
    return found


def detect_conflicting_base_url(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    *,
    env: Mapping[str, str] | None = None,
    claude_config_home: Path | None = None,
) -> tuple[str, str] | None:
    """Return ``(source, url)`` if a non-guard ``ANTHROPIC_BASE_URL`` is configured.

    Checks the process environment and the ``env`` block of Claude Code's
    user, project (current directory) and managed settings, so enabling the
    guard never silently bypasses a user's existing gateway.
    """
    env_map = os.environ if env is None else env
    env_url = (env_map.get("ANTHROPIC_BASE_URL") or "").strip()
    if env_url and not _is_guard_url(env_url, host, port):
        return ("environment variable ANTHROPIC_BASE_URL", env_url)
    for source, cfg_url in _settings_base_urls(claude_config_home):
        if not _is_guard_url(cfg_url, host, port):
            return (source, cfg_url)
    return None


_SETTING_SOURCES_EMPTY = re.compile(r"""--setting-sources(?:=|\s+)(?:""|''|(?=\s|$))""")
_INLINE_BASE_URL = re.compile(r"""ANTHROPIC_BASE_URL=["']?([^\s"';]+)""")
_SHELL_CLAUDE_PRINT = re.compile(r"""(?:^|[\s;&|(/"'])claude["']?\s+(?:-p|--print)\b""")
_AUTO_PICK = re.compile(r"""claude-auto|\bccswap["']?\s+run\b""")


def _launch_agent_args(data: dict[str, Any]) -> list[str]:
    args: list[str] = []
    program = data.get("Program")
    if isinstance(program, str):
        args.append(program)
    program_args = data.get("ProgramArguments")
    if isinstance(program_args, list):
        args += [a for a in program_args if isinstance(a, str)]
    return args


def _inspect_launch_agent(
    data: dict[str, Any], host: str, port: int
) -> tuple[bool, str | None]:
    """``(runs Claude Code without auto-pick, guard bypass or None)`` for one job."""
    args = _launch_agent_args(data)
    text = " ".join(args)
    direct = any(a == "claude" or a.endswith("/claude") for a in args) or any(
        _SHELL_CLAUDE_PRINT.search(a) for a in args if any(c.isspace() for c in a)
    )
    auto_pick = _AUTO_PICK.search(text) is not None
    no_auto_pick = direct and not auto_pick
    if not (direct or auto_pick):
        return False, None  # a job that never starts Claude Code can't bypass its guard

    bypass: str | None = None
    env_vars = data.get("EnvironmentVariables")
    env_url = env_vars.get("ANTHROPIC_BASE_URL") if isinstance(env_vars, dict) else None
    inline = _INLINE_BASE_URL.search(text)
    if isinstance(env_url, str) and env_url.strip() and not _is_guard_url(env_url, host, port):
        bypass = f"sets ANTHROPIC_BASE_URL={env_url.strip()}"
    elif inline and not _is_guard_url(inline.group(1), host, port):
        bypass = f"sets ANTHROPIC_BASE_URL={inline.group(1)}"
    elif _SETTING_SOURCES_EMPTY.search(text) or any(
        a == "--setting-sources" and i + 1 < len(args) and args[i + 1] == ""
        for i, a in enumerate(args)
    ):
        bypass = 'passes --setting-sources "" (skips user settings)'
    return no_auto_pick, bypass


def scan_launch_agents(
    directory: Path | None = None, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT
) -> list[dict[str, Any]]:
    """LaunchAgents that start Claude Code without auto-pick or bypass the guard.

    Read-only. Skips ``Disabled`` jobs and plists that can't be parsed.
    """
    import plistlib

    directory = directory or Path.home() / "Library" / "LaunchAgents"
    try:
        plists = sorted(directory.glob("*.plist"))
    except OSError:
        return []
    findings: list[dict[str, Any]] = []
    for plist in plists:
        try:
            with plist.open("rb") as fh:
                data = plistlib.load(fh)
        except Exception:  # noqa: BLE001, S112 - an unreadable plist is skipped, not fatal
            continue
        if not isinstance(data, dict) or data.get("Disabled") is True:
            continue
        no_auto_pick, bypass = _inspect_launch_agent(data, host, port)
        if not no_auto_pick and bypass is None:
            continue
        label = data.get("Label")
        findings.append({
            "label": label if isinstance(label, str) and label else plist.stem,
            "plist": str(plist),
            "noAutoPick": no_auto_pick,
            "bypass": bypass,
        })
    return findings


def coverage_report(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    *,
    env: Mapping[str, str] | None = None,
    claude_config_home: Path | None = None,
    launch_agents_dir: Path | None = None,
) -> dict[str, Any]:
    """Whether Claude Code is routed through this guard, and which launchd jobs aren't covered.

    ``routing`` is ``routed`` when the effective ``ANTHROPIC_BASE_URL`` (settings
    ``env``, else the shell) is this guard, ``conflict`` when it points elsewhere,
    ``not-routed`` when unset.
    """
    config_home = claude_config_home or paths.get_claude_config_home()
    configured = _settings_base_urls(config_home)
    env_map = os.environ if env is None else env
    shell_url = (env_map.get("ANTHROPIC_BASE_URL") or "").strip()
    source, base_url = configured[-1] if configured else (None, None)
    if base_url is None and shell_url:
        # No settings value, so the exported shell variable is what Claude Code uses.
        source, base_url = "environment variable ANTHROPIC_BASE_URL", shell_url
    if base_url is None:
        routing = "not-routed"
    elif _is_guard_url(base_url, host, port):
        routing = "routed"
    else:
        routing = "conflict"
    return {
        "routing": routing,
        "source": source,
        "baseUrl": base_url,
        "settingsPath": str(config_home / "settings.json"),
        # Only an override when settings chose the route; otherwise the shell value is ``baseUrl``.
        "shellOverride": (
            shell_url if configured and shell_url and not _is_guard_url(shell_url, host, port) else None
        ),
        "launchAgents": (
            scan_launch_agents(launch_agents_dir, host, port) if sys.platform == "darwin" else []
        ),
    }


def check_no_conflicting_base_url(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    *,
    env: Mapping[str, str] | None = None,
    claude_config_home: Path | None = None,
) -> None:
    """Raise ``ValueError`` if a non-guard ``ANTHROPIC_BASE_URL`` is configured."""
    conflict = detect_conflicting_base_url(
        host, port, env=env, claude_config_home=claude_config_home
    )
    if conflict is not None:
        source, existing = conflict
        raise ValueError(
            f"ANTHROPIC_BASE_URL is already configured in {source} ({existing!r}); "
            f"refusing to enable ccswap guard ({format_url(host, port)}) because "
            "pointing Claude Code at the guard would silently bypass your existing gateway."
        )


def extract_request_token(headers: Any) -> str | None:
    """Extract the raw bearer token or API key from request headers."""
    raw = headers.get("Authorization") or headers.get("x-api-key") or ""
    raw = raw.strip()
    if not raw:
        return None
    if raw.lower().startswith("bearer "):
        raw = raw[7:].strip()
    return raw or None


def token_fingerprint(headers: Any) -> str | None:
    """Return a non-reversible 16-hex-char hash of the caller's auth token."""
    raw = extract_request_token(headers)
    if not raw:
        return None
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def account_key(email: str, org_uuid: str = "") -> str:
    """Non-reversible 16-hex-char key for a managed ccswap account."""
    identity = f"{email.strip().lower()}\0{org_uuid or ''}"
    return "acct:" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]


def _token_hash(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _extract_credential_token(credentials: str | None) -> str | None:
    if not credentials:
        return None
    if looks_like_api_key(credentials):
        return credentials.strip()
    return oauth.extract_access_token(credentials)


class _GuardStoreHost:
    """Minimal data-only host view for :class:`CredentialStore`."""

    def __init__(self, backup_root: Path) -> None:
        self.platform = Platform.detect()
        self.credential_backend = load_credential_settings(backup_root).backend
        self.credentials_dir = backup_root / "credentials"
        self.sequence_file = backup_root / "sequence.json"
        self._logger = _logger


def _read_active_claude_identity() -> tuple[str, str] | None:
    """Read ``(email, organizationUuid)`` from the active ``.claude.json``."""
    cfg_path = paths.get_global_config_path()
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    oauth_account = data.get("oauthAccount")
    if not isinstance(oauth_account, dict):
        return None
    email = oauth_account.get("emailAddress") or ""
    if not isinstance(email, str) or not email.strip():
        return None
    org_uuid = oauth_account.get("organizationUuid") or ""
    return (email.strip(), org_uuid if isinstance(org_uuid, str) else "")


class AccountTokenResolver:
    """Map an incoming bearer token / API key to its managed ccswap account key.

    Reads the ccswap account roster (``sequence.json``), backup credentials
    (via :class:`CredentialStore`), active Claude Code credentials, and
    per-account session profile credentials so OAuth token refreshes still
    resolve to the same account key.
    """

    def __init__(self, backup_root: Path | None = None) -> None:
        self.backup_root = backup_root or paths.get_backup_root()
        self._store = CredentialStore(_GuardStoreHost(self.backup_root))
        self._lock = threading.Lock()
        # Held only while a rescan runs, so mapped tokens never wait on Keychain reads.
        self._refresh_lock = threading.Lock()
        self._token_to_account: dict[str, str] = {}
        self._seq_stat: tuple[int, int, int] | None = None
        self._refreshed = False
        self._misses: dict[str, float] = {}  # token hash -> when a rescan last missed it
        self._clock = time.monotonic
        self._sleep = time.sleep
        self._retry_delay_s = _STORE_RETRY_DELAY_S
        self._last_build_degraded = False

    def _reset_transient_keychain_backoff(self) -> None:
        """Clear a transient Keychain cooldown so guard can re-probe promptly.

        ``CredentialStore`` backs off Keychain reads for 60s after a single
        ``security`` timeout (tuned for menu-bar polling). Inside the guard
        proxy, a 60s lockout would turn one brief Keychain stall during token
        rotation into a minute of refused requests. Only clears transient read
        backoffs; never overrides an explicit file-mode pin.
        """
        if (
            getattr(self._store, "_file_mode_is_ours", False)
            or getattr(self._store, "_residual_verdict", None) is False
        ):
            return
        if hasattr(self._store, "_keychain_usable_cache"):
            self._store._keychain_usable_cache = None
        if hasattr(self._store, "_keychain_disabled_until"):
            self._store._keychain_disabled_until = 0.0
        if hasattr(self._store, "_keychain_op_failed"):
            self._store._keychain_op_failed = False

    def _arm_keychain_backoff(self) -> None:
        """Record a session-profile Keychain failure in the store's cooldown.

        Mirrors what ``CredentialStore`` does after its own Keychain timeout, so
        one stalled read costs the scan one retry budget instead of one per
        profile. ``resolve_detailed`` clears it before its single re-scan.
        """
        if hasattr(self._store, "_keychain_op_failed"):
            self._store._keychain_op_failed = True
        if hasattr(self._store, "_keychain_usable_cache"):
            self._store._keychain_usable_cache = False
        if hasattr(self._store, "_keychain_disabled_until"):
            self._store._keychain_disabled_until = (
                time.monotonic() + KEYCHAIN_RECHECK_COOLDOWN_S
            )

    def _sequence_stat(self) -> tuple[int, int, int] | None:
        try:
            st = (self.backup_root / "sequence.json").stat()
            return (st.st_ino, st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def _read_sequence(self) -> dict[str, Any] | None:
        seq_path = self.backup_root / "sequence.json"
        try:
            data = json.loads(seq_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def _build_map(self, previous: dict[str, str]) -> tuple[dict[str, str], tuple[int, int, int] | None]:
        degraded = False
        # Read before the scan and compared after it: an account switch in between
        # means the scan saw a mix of the two accounts' credentials.
        active_identity = _read_active_claude_identity()
        seq_stat = self._sequence_stat()
        data = self._read_sequence()
        accounts = data.get("accounts") if isinstance(data, dict) else None
        if not isinstance(accounts, dict) or not accounts:
            self._last_build_degraded = False
            return {}, seq_stat

        slot_keys: dict[str, str] = {}
        new_map: dict[str, str] = {}

        for slot, info in accounts.items():
            if not isinstance(info, dict):
                continue
            email = info.get("email") or ""
            if not isinstance(email, str) or not email.strip():
                continue
            org_uuid = info.get("organizationUuid") or ""
            if not isinstance(org_uuid, str):
                org_uuid = ""
            acct = account_key(email, org_uuid)
            slot_str = str(slot)
            slot_keys[slot_str] = acct

            # 1. Per-account backup credentials (Keychain or .enc via CredentialStore).
            backup_failed: list[bool] = []
            try:
                backup_creds = self._store._read_account_credentials(
                    slot_str, email, backup_failed, cached=False
                )
            except TypeError:
                try:
                    backup_creds = self._store._read_account_credentials(
                        slot_str, email, cached=False
                    )
                except Exception:
                    backup_creds = ""
                    degraded = True
            except Exception:
                backup_creds = ""
                degraded = True
            if backup_failed:
                degraded = True
            tok = _extract_credential_token(backup_creds)
            if tok:
                new_map[_token_hash(tok)] = acct

            # 2. Retained previous backup generation (covers in-flight requests during rotation).
            prev_failed: list[bool] = []
            try:
                prev_creds = self._store._read_previous_backup(slot_str, email, prev_failed)
            except TypeError:
                try:
                    prev_creds = self._store._read_previous_backup(slot_str, email)
                except Exception:
                    prev_creds = ""
                    degraded = True
            except Exception:
                prev_creds = ""
                degraded = True
            if prev_failed:
                degraded = True
            prev_tok = _extract_credential_token(prev_creds)
            if prev_tok:
                new_map.setdefault(_token_hash(prev_tok), acct)

            # 3. Per-account session profile credentials (`ccswap run` rotates in place).
            try:
                sdir = session.session_dir_for(self.backup_root, slot_str, email)
                if sdir.is_dir() and not session.session_identity_drifted(sdir, email, org_uuid):
                    kc_backed_off = (
                        self._store._keychain_platform()
                        and getattr(self._store, "_keychain_disabled_until", 0.0) > time.monotonic()
                    )
                    if kc_backed_off:
                        degraded = True
                    else:
                        screds = session.read_config_dir_credentials(
                            str(sdir),
                            strict_keychain=True,
                            use_keychain=self._store._keychain_platform(),
                        )
                        stok = _extract_credential_token(screds)
                        if stok:
                            new_map[_token_hash(stok)] = acct
            except CredentialReadError:
                degraded = True
                # The strict read already retried; arm the store's cooldown so the
                # remaining profiles skip Keychain instead of each stalling again.
                self._arm_keychain_backoff()
            except Exception:
                degraded = True

        # 4. Active Claude Code credentials (Claude Code refreshes tokens in place here).
        active_slot: str | None = None
        if active_identity is not None:
            live_email, live_org = active_identity
            for slot_str, info in accounts.items():
                if not isinstance(info, dict):
                    continue
                if (
                    info.get("email") == live_email
                    and (info.get("organizationUuid") or "") == live_org
                ):
                    active_slot = str(slot_str)
                    break

        atok: str | None = None
        if active_slot is not None and active_slot in slot_keys:
            try:
                active_res = self._store._read_active_credentials()
                active_creds = active_res.value
                if getattr(active_res, "keychain_unavailable", False) or getattr(
                    active_res, "degraded", False
                ):
                    degraded = True
            except Exception:
                active_creds = None
                degraded = True
            atok = _extract_credential_token(active_creds)
        if _read_active_claude_identity() != active_identity:
            # Mid-switch: the active token can't be attributed, and a miss now would
            # be cached as a 403. Degraded makes the caller answer with a retryable 503.
            degraded = True
        elif atok and active_slot is not None:
            new_map.setdefault(_token_hash(atok), slot_keys[active_slot])

        # Also check an active managed API-key slot (which has no oauthAccount).
        active_num = data.get("activeAccountNumber") if isinstance(data, dict) else None
        if active_num is not None:
            active_num_str = str(active_num)
            active_info = accounts.get(active_num_str)
            if (
                isinstance(active_info, dict)
                and active_info.get("kind") == "api_key"
                and active_num_str in slot_keys
            ):
                managed_failed: list[bool] = []
                try:
                    managed_key = self._store._read_managed_key(managed_failed)
                except TypeError:
                    try:
                        managed_key = self._store._read_managed_key()
                    except Exception:
                        managed_key = ""
                        degraded = True
                except Exception:
                    managed_key = ""
                    degraded = True
                if managed_failed:
                    degraded = True
                mtok = _extract_credential_token(managed_key)
                if mtok:
                    new_map[_token_hash(mtok)] = slot_keys[active_num_str]

        # Preserve prior-generation mappings only for accounts still in sequence.json.
        active_account_keys = set(slot_keys.values())
        for th, ak in previous.items():
            if ak in active_account_keys and th not in new_map:
                new_map[th] = ak

        self._last_build_degraded = degraded
        return new_map, seq_stat

    def _settled(self, th: str) -> tuple[bool, str | None]:
        """Under ``_lock``: (answer known without a rescan, account or None)."""
        if self._sequence_stat() != self._seq_stat or not self._refreshed:
            return False, None
        hit = self._token_to_account.get(th)
        if hit is not None:
            return True, hit
        # A token that already missed rescans at most once per MISS_RESCAN_S, so a
        # stray token can't turn every request into Keychain reads. A new token
        # (e.g. one Claude Code just refreshed) still rescans right away.
        missed_at = self._misses.get(th)
        return missed_at is not None and self._clock() - missed_at < MISS_RESCAN_S, None

    def resolve_detailed(self, raw_token: str | None) -> tuple[str | None, bool]:
        """Return ``(account_key, store_unavailable)`` for ``raw_token``.

        When a credential-store read fails (e.g. macOS Keychain timeout or lock)
        and ``raw_token`` is unmapped, retries once after clearing the store's
        transient Keychain cooldown. If the store is still unreadable, avoids
        caching the negative miss and sets ``store_unavailable=True`` so callers
        can return a retryable HTTP 503 instead of a fatal HTTP 403.
        """
        if not raw_token:
            return None, False
        th = _token_hash(raw_token)
        with self._lock:
            known, hit = self._settled(th)
            if known:
                return hit, False
        with self._refresh_lock:
            with self._lock:  # another thread may have just rescanned
                known, hit = self._settled(th)
                if known:
                    return hit, False
                previous = dict(self._token_to_account)
            self._reset_transient_keychain_backoff()
            self._last_build_degraded = False
            new_map, seq_stat = self._build_map(previous)
            degraded = self._last_build_degraded
            if th not in new_map and degraded:
                if self._retry_delay_s > 0:
                    self._sleep(self._retry_delay_s)
                self._reset_transient_keychain_backoff()
                self._last_build_degraded = False
                new_map, seq_stat = self._build_map(new_map)
                degraded = self._last_build_degraded
            with self._lock:
                self._token_to_account = new_map
                self._seq_stat = seq_stat
                self._refreshed = True
                now = self._clock()
                self._misses = {h: t for h, t in self._misses.items() if now - t < MISS_RESCAN_S}
                hit = new_map.get(th)
                if hit is None:
                    if not degraded:
                        self._misses[th] = now
                    return None, degraded
                return hit, False

    def resolve(self, raw_token: str | None) -> str | None:
        """Return the account key for ``raw_token``, or ``None`` if unmapped."""
        account_id, _unavailable = self.resolve_detailed(raw_token)
        return account_id


def _parse_epoch_header(value: str | None) -> float | None:
    if not value:
        return None
    try:
        ts = float(value.strip())
    except ValueError:
        return None
    return ts if math.isfinite(ts) and ts > 0 else None


def _is_messages_post(method: str, path: str) -> bool:
    if method.upper() != "POST":
        return False
    # Split off the query by hand: urlsplit reads "//v1/messages" as host "v1".
    clean = re.sub(r"/+", "/", path.split("?", 1)[0]).rstrip("/")
    return clean == "/v1/messages"


def _ssl_context() -> ssl.SSLContext:
    try:
        import truststore

        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except Exception:
        return ssl.create_default_context()


def _open_upstream_connection(
    scheme: str,
    upstream_host: str,
    upstream_port: int,
    upstream_netloc: str,
    ctx: ssl.SSLContext | None,
) -> http.client.HTTPConnection:
    """Open an HTTP(S) connection to upstream, honoring HTTPS_PROXY / NO_PROXY."""
    if scheme != "https":
        return http.client.HTTPConnection(
            upstream_host,
            upstream_port,
            timeout=_UPSTREAM_TIMEOUT_S,
        )

    proxies = urllib.request.getproxies_environment()
    proxy_url = proxies.get("https")
    bypass = (
        urllib.request.proxy_bypass_environment(upstream_host, proxies)
        or urllib.request.proxy_bypass_environment(upstream_netloc, proxies)
    )
    if proxy_url and not bypass:
        parsed_proxy = urlsplit(proxy_url if "://" in proxy_url else f"http://{proxy_url}")
        proxy_host = parsed_proxy.hostname
        if proxy_host:
            proxy_port = parsed_proxy.port or (
                443 if parsed_proxy.scheme.lower() == "https" else 80
            )
            tunnel_headers: dict[str, str] | None = None
            if parsed_proxy.username is not None:
                user = unquote(parsed_proxy.username)
                pwd = unquote(parsed_proxy.password or "")
                creds = base64.b64encode(f"{user}:{pwd}".encode("utf-8")).decode("ascii")
                tunnel_headers = {"Proxy-Authorization": f"Basic {creds}"}
            conn = http.client.HTTPSConnection(
                proxy_host,
                proxy_port,
                timeout=_UPSTREAM_TIMEOUT_S,
                context=ctx,
            )
            conn.set_tunnel(upstream_host, upstream_port, headers=tunnel_headers)
            return conn

    return http.client.HTTPSConnection(
        upstream_host,
        upstream_port,
        timeout=_UPSTREAM_TIMEOUT_S,
        context=ctx,
    )


@dataclass(frozen=True)
class TripRecord:
    reason: str
    tripped_at: float
    resets_at: float
    max_pct: float | None = None
    overage_status: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "reason": self.reason,
            "trippedAt": round(self.tripped_at, 3),
            "resetsAt": round(self.resets_at, 3),
            "maxPct": None if self.max_pct is None else round(self.max_pct, 2),
            "overageStatus": self.overage_status,
        }

    @classmethod
    def from_dict(cls, data: Any) -> TripRecord | None:
        if not isinstance(data, dict):
            return None
        reason = data.get("reason")
        tripped_at = data.get("trippedAt")
        resets_at = data.get("resetsAt")
        if not isinstance(reason, str) or not reason:
            return None
        if (
            isinstance(tripped_at, bool)
            or not isinstance(tripped_at, (int, float))
            or not math.isfinite(tripped_at)
        ):
            return None
        if (
            isinstance(resets_at, bool)
            or not isinstance(resets_at, (int, float))
            or not math.isfinite(resets_at)
        ):
            return None
        max_pct_raw = data.get("maxPct")
        max_pct: float | None = None
        if max_pct_raw is not None:
            if (
                isinstance(max_pct_raw, bool)
                or not isinstance(max_pct_raw, (int, float))
                or not math.isfinite(max_pct_raw)
            ):
                return None
            max_pct = float(max_pct_raw)
        overage_raw = data.get("overageStatus")
        overage_status = overage_raw if isinstance(overage_raw, str) else None
        return cls(
            reason=reason,
            tripped_at=float(tripped_at),
            resets_at=float(resets_at),
            max_pct=max_pct,
            overage_status=overage_status,
        )


class GuardState:
    """Thread-safe circuit-breaker table keyed by account key."""

    def __init__(
        self,
        *,
        block_extra_usage: bool = True,
        block_threshold: float = 98.0,
        state_path: Path | None = None,
        clock=time.time,
    ) -> None:
        self.block_extra_usage = block_extra_usage
        self.block_threshold = block_threshold
        self.state_path = state_path
        self._clock = clock
        self._lock = threading.Lock()
        self._tripped: dict[str, TripRecord] = {}
        self.forwarded_requests: int = 0
        self.blocked_requests: int = 0

    def load(self) -> int:
        """Load active (non-expired) blocks from ``state_path`` into memory."""
        if self.state_path is None:
            return 0
        try:
            raw = self.state_path.read_text(encoding="utf-8")
        except OSError:
            return 0
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            _logger.debug("guard state file is corrupt; starting fresh")
            return 0
        if not isinstance(data, dict):
            return 0

        now = self._clock()
        entries = data.get("trippedAccounts")
        if not isinstance(entries, dict):
            entries = {}

        loaded = 0
        with self._lock:
            for key, raw_rec in entries.items():
                if not isinstance(key, str) or not key:
                    continue
                record = TripRecord.from_dict(raw_rec)
                if record is None or record.resets_at <= now:
                    continue
                existing = self._tripped.get(key)
                if existing is None or record.resets_at > existing.resets_at:
                    self._tripped[key] = record
                loaded += 1
            fwd = data.get("forwardedRequests")
            if isinstance(fwd, int) and not isinstance(fwd, bool) and fwd >= 0:
                self.forwarded_requests = max(self.forwarded_requests, fwd)
            blk = data.get("blockedRequests")
            if isinstance(blk, int) and not isinstance(blk, bool) and blk >= 0:
                self.blocked_requests = max(self.blocked_requests, blk)
        return loaded

    def check_blocked(self, account_id: str | None) -> TripRecord | None:
        """Return active TripRecord if ``account_id`` is currently blocked."""
        if not self.block_extra_usage or not account_id:
            return None
        now = self._clock()
        with self._lock:
            record = self._tripped.get(account_id)
            if record is None:
                return None
            if record.resets_at <= now:
                del self._tripped[account_id]
                self._persist_locked()
                return None
            self.blocked_requests += 1
            self._persist_locked()
            return record

    def note_forwarded(self) -> None:
        with self._lock:
            self.forwarded_requests += 1

    def inspect_response_headers(
        self,
        account_id: str | None,
        headers: Any,
        *,
        status_code: int = 200,
    ) -> TripRecord | None:
        """Inspect upstream Anthropic headers and trip ``account_id`` if needed."""
        if not self.block_extra_usage or not account_id:
            return None

        # Case-insensitive lookup helper over http.client.HTTPMessage or dict.
        lower = {str(k).lower(): str(v) for k, v in headers.items()}
        unified_status = lower.get("anthropic-ratelimit-unified-status", "").strip().lower()
        overage_status = (
            lower.get("anthropic-ratelimit-unified-overage-status", "").strip().lower() or None
        )
        overage_billable = overage_status in ("allowed", "allowed_warning")

        parsed = oauth.parse_unified_ratelimit_headers(lower)
        now = self._clock()

        max_pct: float | None = None
        tripped_window_resets: list[float] = []
        threshold_reasons: list[str] = []

        for key, header_prefix in (("five_hour", "5h"), ("seven_day", "7d")):
            win = parsed.get(key)
            if not isinstance(win, dict):
                continue
            pct = win.get("utilization")
            if not isinstance(pct, (int, float)) or isinstance(pct, bool) or not math.isfinite(pct):
                continue
            if max_pct is None or pct > max_pct:
                max_pct = float(pct)
            if overage_billable and pct >= self.block_threshold:
                threshold_reasons.append(
                    f"{header_prefix} utilization {pct:.1f}% >= {self.block_threshold:.1f}%"
                )
                reset_ts = _parse_epoch_header(
                    lower.get(f"anthropic-ratelimit-unified-{header_prefix}-reset")
                )
                if reset_ts is None:
                    reset_ts = poll_policy.parse_reset_ts(win.get("resets_at"))
                if reset_ts is not None and reset_ts > now:
                    tripped_window_resets.append(reset_ts)

        limits = parsed.get("limits")
        if isinstance(limits, list):
            for limit in limits:
                if not isinstance(limit, dict):
                    continue
                pct = limit.get("percent") if "percent" in limit else limit.get("utilization")
                if (
                    not isinstance(pct, (int, float))
                    or isinstance(pct, bool)
                    or not math.isfinite(pct)
                ):
                    continue
                if max_pct is None or pct > max_pct:
                    max_pct = float(pct)
                if overage_billable and pct >= self.block_threshold:
                    scope = limit.get("scope")
                    model = scope.get("model") if isinstance(scope, dict) else None
                    label = (
                        (model.get("display_name") if isinstance(model, dict) else None)
                        or limit.get("kind")
                        or "limit"
                    )
                    threshold_reasons.append(
                        f"{label} utilization {pct:.1f}% >= {self.block_threshold:.1f}%"
                    )
                    reset_ts = poll_policy.parse_reset_ts(limit.get("resets_at"))
                    if reset_ts is not None and reset_ts > now:
                        tripped_window_resets.append(reset_ts)

        threshold_reason = ", ".join(threshold_reasons) if threshold_reasons else None

        reason: str | None = None
        if overage_billable and unified_status == "rejected":
            reason = (
                f"active paid extra usage detected "
                f"(overage-status={overage_status}, unified-status=rejected)"
            )
        elif unified_status == "rejected" and status_code == 200:
            reason = "request billed outside standard quota (unified-status=rejected on 200)"
        elif threshold_reason is not None:
            reason = threshold_reason
        elif unified_status == "rejected":
            reason = "standard quota rejected (unified-status=rejected)"

        if reason is None:
            return None

        unified_reset = _parse_epoch_header(lower.get("anthropic-ratelimit-unified-reset"))
        if tripped_window_resets:
            resets_at = max(tripped_window_resets)
        elif unified_reset is not None and unified_reset > now:
            resets_at = unified_reset
        else:
            resets_at = now + _DEFAULT_RESET_FALLBACK_S

        record = TripRecord(
            reason=reason,
            tripped_at=now,
            resets_at=resets_at,
            max_pct=max_pct,
            overage_status=overage_status,
        )
        with self._lock:
            existing = self._tripped.get(account_id)
            if (
                existing is not None
                and existing.resets_at > now
                and existing.resets_at >= record.resets_at
            ):
                return existing
            self._tripped[account_id] = record
            self._persist_locked()
        _logger.warning(
            "guard tripped account=%s reason=%s resets_in=%ds",
            account_id,
            reason,
            max(0, int(resets_at - now)),
        )
        return record

    def snapshot(self) -> dict[str, Any]:
        now = self._clock()
        with self._lock:
            active = {
                k: v.to_dict()
                for k, v in self._tripped.items()
                if v.resets_at > now
            }
            return {
                "ok": True,
                "blockExtraUsage": self.block_extra_usage,
                "blockThreshold": self.block_threshold,
                "forwardedRequests": self.forwarded_requests,
                "blockedRequests": self.blocked_requests,
                "trippedAccounts": active,
            }

    def _persist_locked(self) -> None:
        if self.state_path is None:
            return
        now = self._clock()
        payload = {
            "updatedAt": round(now, 3),
            "blockExtraUsage": self.block_extra_usage,
            "blockThreshold": self.block_threshold,
            "forwardedRequests": self.forwarded_requests,
            "blockedRequests": self.blocked_requests,
            "trippedAccounts": {
                k: v.to_dict() for k, v in self._tripped.items() if v.resets_at > now
            },
        }
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(self.state_path, json.dumps(payload, indent=2))
        except OSError:
            _logger.debug("guard failed to persist state", exc_info=True)


class _BadRequest(ValueError):
    """The client's request body can't be parsed."""


def _read_request_body(handler: BaseHTTPRequestHandler) -> bytes:
    te = (handler.headers.get("Transfer-Encoding") or "").lower()
    if "chunked" in te:
        chunks: list[bytes] = []
        while True:
            line = handler.rfile.readline()
            if not line:
                break
            size_hex = line.split(b";", 1)[0].strip()
            if not size_hex:
                continue
            try:
                size = int(size_hex, 16)
            except ValueError:
                raise _BadRequest("malformed chunk size") from None
            if size == 0:
                # Consume trailing headers + CRLF.
                while True:
                    trailer = handler.rfile.readline()
                    if not trailer or trailer in (b"\r\n", b"\n"):
                        break
                break
            chunks.append(handler.rfile.read(size))
            handler.rfile.read(2)  # CRLF
        return b"".join(chunks)
    length_raw = handler.headers.get("Content-Length")
    if not length_raw:
        return b""
    try:
        length = int(length_raw)
    except ValueError:
        return b""
    return handler.rfile.read(length) if length > 0 else b""


def make_handler(
    state: GuardState,
    *,
    upstream_url: str = DEFAULT_UPSTREAM,
    ssl_context: ssl.SSLContext | None = None,
    resolve_account: Callable[[str | None], str | None] | None = None,
) -> type[BaseHTTPRequestHandler]:
    """Build a streaming HTTP handler forwarding to ``upstream_url``."""
    parsed_upstream = urlsplit(upstream_url)
    scheme = parsed_upstream.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"Unsupported upstream scheme: {scheme!r}")
    upstream_host = parsed_upstream.hostname or ""
    upstream_port = parsed_upstream.port or (443 if scheme == "https" else 80)
    upstream_netloc = parsed_upstream.netloc
    base_path = parsed_upstream.path.rstrip("/")
    ctx = ssl_context if ssl_context is not None else (_ssl_context() if scheme == "https" else None)

    if resolve_account is None:
        default_root = state.state_path.parent if state.state_path is not None else paths.get_backup_root()
        resolver_detailed_fn: Callable[[str | None], tuple[str | None, bool]] = (
            AccountTokenResolver(default_root).resolve_detailed
        )
    else:
        owner = getattr(resolve_account, "__self__", None)
        if owner is not None and hasattr(owner, "resolve_detailed") and getattr(resolve_account, "__name__", None) == "resolve":
            resolver_detailed_fn = owner.resolve_detailed
        else:
            resolver_detailed_fn = lambda tok: (resolve_account(tok), False)

    # Hashes of unmanaged API keys already logged, so each is logged once.
    logged_api_keys: set[str] = set()
    logged_api_keys_lock = threading.Lock()

    class GuardHandler(BaseHTTPRequestHandler):
        server_version = "ccswap-guard"
        protocol_version = "HTTP/1.0"
        timeout = _UPSTREAM_TIMEOUT_S

        def log_message(self, fmt: str, *args: Any) -> None:
            _logger.debug("guard %s " + fmt, self.address_string(), *args)

        def _send_json(self, status: int, payload: dict[str, Any], extra_headers: dict[str, str] | None = None) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()

        def _handle(self) -> None:
            if self.command == "GET" and urlsplit(self.path).path == "/_ccswap/health":
                self._send_json(200, state.snapshot())
                return

            raw_token = extract_request_token(self.headers)
            if raw_token:
                account_id, store_unavailable = resolver_detailed_fn(raw_token)
            else:
                account_id, store_unavailable = None, False
            unmanaged = not account_id and state.block_extra_usage and _is_messages_post(
                self.command, self.path
            )
            if unmanaged and not store_unavailable and looks_like_api_key(raw_token):
                # API-key traffic bills the key's API org, never a subscription's
                # extra usage, so forward it unchanged (e.g. a script with its own
                # ANTHROPIC_API_KEY that inherited the guard's base URL).
                key_hash = _token_hash(raw_token or "")[:16]
                with logged_api_keys_lock:
                    first = key_hash not in logged_api_keys
                    logged_api_keys.add(key_hash)
                if first:
                    _logger.info(
                        "guard forwarding unmanaged API key key=%s (not a ccswap account)",
                        key_hash,
                    )
                unmanaged = False
            # With blocking off there's nothing to decide, so an unknown token passes too.
            if unmanaged:
                if store_unavailable:
                    _logger.warning(
                        "guard temporarily refused POST /v1/messages: credential store unreadable (returning 503)"
                    )
                    self._send_json(
                        503,
                        {
                            "type": "error",
                            "error": {
                                "type": "api_error",
                                "message": (
                                    "ccswap guard temporarily refused this request: could not "
                                    "read managed account credentials (Keychain timed out or "
                                    "locked). Retrying shortly."
                                ),
                            },
                        },
                        extra_headers={
                            "Retry-After": str(_STORE_RETRY_AFTER_S),
                            "x-ccswap-guard-refused": "true",
                            "x-ccswap-guard-reason": "credential-store-unavailable",
                        },
                    )
                    return
                _logger.warning(
                    "guard refused POST /v1/messages: auth token did not match any managed account (returning 403)"
                )
                self._send_json(
                    403,
                    {
                        "type": "error",
                        "error": {
                            "type": "permission_error",
                            "message": (
                                "ccswap guard refused this request: its auth token doesn't match "
                                "any managed ccswap account. If you just logged in, run "
                                "`ccswap add` to register the account; if it's already added, "
                                "check that the guard can read its credentials (Keychain "
                                "unlocked) and retry."
                            ),
                        },
                    },
                    extra_headers={"x-ccswap-guard-refused": "true"},
                )
                return

            if _is_messages_post(self.command, self.path):
                trip = state.check_blocked(account_id)
                if trip is not None:
                    now = state._clock()
                    retry_after = max(1, int(math.ceil(trip.resets_at - now)))
                    self._send_json(
                        429,
                        {
                            "type": "error",
                            "error": {
                                "type": "rate_limit_error",
                                "message": (
                                    f"ccswap guard blocked this request to prevent paid extra usage "
                                    f"({trip.reason}; resets in {retry_after}s). "
                                    "Start a new session via `ccswap run --auto-pick` or wait for quota reset."
                                ),
                            },
                        },
                        extra_headers={
                            "Retry-After": str(retry_after),
                            "anthropic-ratelimit-unified-status": "rejected",
                            "anthropic-ratelimit-unified-reset": str(int(trip.resets_at)),
                            "x-ccswap-guard-blocked": "true",
                        },
                    )
                    return

            try:
                body = _read_request_body(self)
            except _BadRequest as exc:
                self._send_json(
                    400,
                    {"type": "error", "error": {"type": "invalid_request_error", "message": f"ccswap guard: {exc}"}},
                )
                return
            out_headers: dict[str, str] = {}
            for k, v in self.headers.items():
                if k.lower() in _HOP_BY_HOP or k.lower() == "content-length":
                    continue
                out_headers[k] = v
            out_headers["Host"] = upstream_netloc
            if body:
                out_headers["Content-Length"] = str(len(body))

            target_path = f"{base_path}{self.path}" if base_path else self.path
            conn: http.client.HTTPConnection | None = None
            headers_sent = False
            try:
                conn = _open_upstream_connection(
                    scheme, upstream_host, upstream_port, upstream_netloc, ctx
                )
                conn.request(self.command, target_path, body=body or None, headers=out_headers)
                resp = conn.getresponse()
                state.note_forwarded()
                state.inspect_response_headers(account_id, resp.headers, status_code=resp.status)

                headers_sent = True
                self.send_response(resp.status, resp.reason)
                for k, v in resp.getheaders():
                    lk = k.lower()
                    if lk in _HOP_BY_HOP:
                        continue
                    self.send_header(k, v)
                self.end_headers()

                if self.command != "HEAD":
                    while True:
                        chunk = (
                            resp.read1(_STREAM_CHUNK_BYTES)
                            if hasattr(resp, "read1")
                            else resp.read(_STREAM_CHUNK_BYTES)
                        )
                        if not chunk:
                            break
                        try:
                            self.wfile.write(chunk)
                            self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError):
                            break
            except Exception as exc:
                _logger.warning("guard upstream error: %s", type(exc).__name__)
                if headers_sent:
                    self.close_connection = True
                else:
                    try:
                        self._send_json(
                            502,
                            {
                                "type": "error",
                                "error": {
                                    "type": "api_error",
                                    "message": f"ccswap guard upstream error: {type(exc).__name__}",
                                },
                            },
                        )
                    except OSError:
                        pass
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except OSError:
                        pass

        do_GET = _handle
        do_POST = _handle
        do_PUT = _handle
        do_PATCH = _handle
        do_DELETE = _handle
        do_HEAD = _handle
        do_OPTIONS = _handle

    return GuardHandler


def health_check(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, timeout: float = 1.5) -> dict[str, Any] | None:
    """Query the local guard proxy's health endpoint, returning None if unreachable."""
    conn: http.client.HTTPConnection | None = None
    try:
        conn = http.client.HTTPConnection(host.strip("[]"), port, timeout=timeout)
        conn.request("GET", "/_ccswap/health")
        resp = conn.getresponse()
        if resp.status != 200:
            return None
        data = json.loads(resp.read().decode("utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, http.client.HTTPException, ValueError):
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass


def serve(
    host: str = DEFAULT_HOST,
    port: int | None = None,
    *,
    upstream_url: str = DEFAULT_UPSTREAM,
    backup_root: Path | None = None,
    settings: GuardSettings | None = None,
    resolve_account: Callable[[str | None], str | None] | None = None,
    debug: bool = False,
) -> None:
    """Run the loopback guard proxy until interrupted."""
    if not is_loopback(host):
        raise ValueError(
            f"ccswap guard refuses to bind to non-loopback address {host!r}; "
            "use 127.0.0.1 or ::1."
        )
    root = backup_root or paths.get_backup_root()
    cfg = settings or load_guard_settings(root)
    listen_port = cfg.port if port is None else port
    check_no_conflicting_base_url(host, listen_port)
    logging.basicConfig(
        level=logging.DEBUG if debug else logging.WARNING,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    state = GuardState(
        block_extra_usage=cfg.block_extra_usage,
        block_threshold=cfg.block_threshold,
        state_path=root / "guard-state.json",
    )
    state.load()
    resolver_fn = resolve_account or AccountTokenResolver(root).resolve
    server_cls = hub.http_server_class(host)
    server = server_cls(
        (host.strip("[]"), listen_port),
        make_handler(state, upstream_url=upstream_url, resolve_account=resolver_fn),
    )
    try:
        server.serve_forever()
    finally:
        server.server_close()
