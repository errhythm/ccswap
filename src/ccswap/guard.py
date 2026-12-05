"""Local loopback HTTP proxy that blocks Anthropic Extra Usage overages.

Point Claude Code at ``ANTHROPIC_BASE_URL=http://127.0.0.1:8318`` (via
``ccswap guard serve`` or ``ccswap guard install``). Every request is streamed
transparently to ``https://api.anthropic.com`` with zero buffering for SSE.
Response headers are inspected in real time for ``anthropic-ratelimit-unified-*``
signals; the moment an account enters active paid extra usage or crosses
``guard.blockThreshold`` (default 98%), subsequent ``POST /v1/messages`` calls
for that token hash are short-circuited locally with a synthetic HTTP 429
``rate_limit_error`` until the reported reset window elapses.

Security properties:
- Refuses to bind to any non-loopback address.
- Keys state strictly by a truncated SHA-256 hash of the bearer/API token; raw
  tokens and email addresses are never logged or written to disk.
- Only blocks ``POST /v1/messages`` for a tripped token hash; other accounts'
  tokens and non-message endpoints (such as OAuth refresh or usage checks)
  remain unaffected.
"""

from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import logging
import math
import ssl
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ccswap import oauth, paths
from ccswap.fsutil import atomic_write_text
from ccswap.settings import GuardSettings, load_guard_settings

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8318
DEFAULT_UPSTREAM = "https://api.anthropic.com"
_DEFAULT_RESET_FALLBACK_S = 300.0
_STREAM_CHUNK_BYTES = 8192
_UPSTREAM_TIMEOUT_S = 300.0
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


def token_fingerprint(headers: Any) -> str | None:
    """Return a non-reversible 16-hex-char hash of the caller's auth token."""
    raw = headers.get("Authorization") or headers.get("x-api-key") or ""
    raw = raw.strip()
    if not raw:
        return None
    if raw.lower().startswith("bearer "):
        raw = raw[7:].strip()
    if not raw:
        return None
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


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
    clean = urlsplit(path).path.rstrip("/")
    return clean == "/v1/messages"


def _ssl_context() -> ssl.SSLContext:
    try:
        import truststore

        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except Exception:
        return ssl.create_default_context()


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


class GuardState:
    """Thread-safe circuit-breaker table keyed by token fingerprint."""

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

    def check_blocked(self, token_key: str | None) -> TripRecord | None:
        """Return active TripRecord if ``token_key`` is currently blocked."""
        if not self.block_extra_usage or not token_key:
            return None
        now = self._clock()
        with self._lock:
            record = self._tripped.get(token_key)
            if record is None:
                return None
            if record.resets_at <= now:
                del self._tripped[token_key]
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
        token_key: str | None,
        headers: Any,
        *,
        status_code: int = 200,
    ) -> TripRecord | None:
        """Inspect upstream Anthropic headers and trip ``token_key`` if needed."""
        if not self.block_extra_usage or not token_key:
            return None

        # Case-insensitive lookup helper over http.client.HTTPMessage or dict.
        lower = {str(k).lower(): str(v) for k, v in headers.items()}
        unified_status = lower.get("anthropic-ratelimit-unified-status", "").strip().lower()
        overage_status = lower.get("anthropic-ratelimit-unified-overage-status", "").strip().lower() or None

        parsed = oauth.parse_unified_ratelimit_headers(lower)
        now = self._clock()

        max_pct: float | None = None
        tripped_window_resets: list[float] = []
        threshold_reason: str | None = None
        for key, header_prefix in (("five_hour", "5h"), ("seven_day", "7d")):
            win = parsed.get(key)
            if not isinstance(win, dict):
                continue
            pct = win.get("utilization")
            if not isinstance(pct, (int, float)) or isinstance(pct, bool) or not math.isfinite(pct):
                continue
            if max_pct is None or pct > max_pct:
                max_pct = float(pct)
            if pct >= self.block_threshold:
                threshold_reason = f"{header_prefix} utilization {pct:.1f}% >= {self.block_threshold:.1f}%"
                reset_ts = _parse_epoch_header(
                    lower.get(f"anthropic-ratelimit-unified-{header_prefix}-reset")
                )
                if reset_ts is not None and reset_ts > now:
                    tripped_window_resets.append(reset_ts)

        reason: str | None = None
        if overage_status == "allowed" and unified_status == "rejected":
            reason = "active paid extra usage detected (overage-status=allowed, unified-status=rejected)"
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
            self._tripped[token_key] = record
            self._persist_locked()
        _logger.warning(
            "guard tripped token=%s reason=%s resets_in=%ds",
            token_key,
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
                "trippedTokens": active,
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
            "trippedTokens": {
                k: v.to_dict() for k, v in self._tripped.items() if v.resets_at > now
            },
        }
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(self.state_path, json.dumps(payload, indent=2))
        except OSError:
            _logger.debug("guard failed to persist state", exc_info=True)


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
            size = int(size_hex, 16)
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

            token_key = token_fingerprint(self.headers)
            if _is_messages_post(self.command, self.path):
                trip = state.check_blocked(token_key)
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

            body = _read_request_body(self)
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
            try:
                if scheme == "https":
                    conn = http.client.HTTPSConnection(
                        upstream_host,
                        upstream_port,
                        timeout=_UPSTREAM_TIMEOUT_S,
                        context=ctx,
                    )
                else:
                    conn = http.client.HTTPConnection(
                        upstream_host,
                        upstream_port,
                        timeout=_UPSTREAM_TIMEOUT_S,
                    )
                conn.request(self.command, target_path, body=body or None, headers=out_headers)
                resp = conn.getresponse()
                state.note_forwarded()
                state.inspect_response_headers(token_key, resp.headers, status_code=resp.status)

                self.send_response(resp.status, resp.reason)
                for k, v in resp.getheaders():
                    lk = k.lower()
                    if lk in _HOP_BY_HOP:
                        continue
                    self.send_header(k, v)
                self.end_headers()

                if self.command != "HEAD":
                    while True:
                        chunk = resp.read1(_STREAM_CHUNK_BYTES) if hasattr(resp, "read1") else resp.read(_STREAM_CHUNK_BYTES)
                        if not chunk:
                            break
                        try:
                            self.wfile.write(chunk)
                            self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError):
                            break
            except Exception as exc:
                _logger.warning("guard upstream error: %s", type(exc).__name__)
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
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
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
    if debug:
        logging.basicConfig(level=logging.DEBUG)
    state = GuardState(
        block_extra_usage=cfg.block_extra_usage,
        block_threshold=cfg.block_threshold,
        state_path=root / "guard-state.json",
    )
    server = ThreadingHTTPServer(
        (host, listen_port),
        make_handler(state, upstream_url=upstream_url),
    )
    try:
        server.serve_forever()
    finally:
        server.server_close()
