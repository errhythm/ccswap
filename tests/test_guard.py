"""Tests for the loopback extra-usage guard proxy (guard.py)."""

from __future__ import annotations

import http.client
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from ccswap import guard
from ccswap.settings import GuardSettings, load_guard_settings, set_setting


class _FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


class _UpstreamState:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str, bytes]] = []
        self.next_status: int = 200
        self.next_headers: dict[str, str] = {}
        self.next_chunks: list[bytes] = [b'{"id":"msg_1","type":"message"}']
        self.content_type: str = "application/json"


def _make_upstream(ustate: _UpstreamState):
    class UpstreamHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def _handle(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length > 0 else b""
            ustate.calls.append((
                self.command,
                self.path,
                self.headers.get("Authorization", ""),
                body,
            ))
            self.send_response(ustate.next_status)
            self.send_header("Content-Type", ustate.content_type)
            for k, v in ustate.next_headers.items():
                self.send_header(k, v)
            full = b"".join(ustate.next_chunks)
            if ustate.content_type == "text/event-stream":
                self.send_header("Connection", "close")
                self.end_headers()
                for chunk in ustate.next_chunks:
                    self.wfile.write(chunk)
                    self.wfile.flush()
            else:
                self.send_header("Content-Length", str(len(full)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(full)
                self.wfile.flush()

        do_GET = _handle
        do_POST = _handle

    return UpstreamHandler


@pytest.fixture
def proxy_env(tmp_path: Path):
    clock = _FakeClock()
    ustate = _UpstreamState()
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), _make_upstream(ustate))
    up_port = upstream.server_address[1]
    t_up = threading.Thread(target=upstream.serve_forever, daemon=True)
    t_up.start()

    state_path = tmp_path / "guard-state.json"
    gstate = guard.GuardState(
        block_extra_usage=True,
        block_threshold=98.0,
        state_path=state_path,
        clock=clock,
    )
    proxy = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        guard.make_handler(gstate, upstream_url=f"http://127.0.0.1:{up_port}"),
    )
    px_port = proxy.server_address[1]
    t_px = threading.Thread(target=proxy.serve_forever, daemon=True)
    t_px.start()

    try:
        yield px_port, ustate, gstate, clock, state_path
    finally:
        proxy.shutdown()
        proxy.server_close()
        upstream.shutdown()
        upstream.server_close()


def _req(port: int, method: str, path: str, *, token: str | None = None, body: bytes = b""):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    conn.request(method, path, body=body or None, headers=headers)
    resp = conn.getresponse()
    raw = resp.read()
    hdrs = {k.lower(): v for k, v in resp.getheaders()}
    status = resp.status
    conn.close()
    return status, hdrs, raw


def test_sse_streaming_passthrough(proxy_env):
    port, ustate, _, _, _ = proxy_env
    ustate.content_type = "text/event-stream"
    ustate.next_chunks = [
        b"event: message_start\ndata: {}\n\n",
        b"event: content_block_delta\ndata: {\"text\":\"hi\"}\n\n",
        b"event: message_stop\ndata: {}\n\n",
    ]
    status, hdrs, raw = _req(port, "POST", "/v1/messages", token="tok-stream", body=b'{"stream":true}')
    assert status == 200
    assert hdrs["content-type"] == "text/event-stream"
    assert raw == b"".join(ustate.next_chunks)
    assert len(ustate.calls) == 1


def test_overage_header_trips_token_blocks_messages_and_isolates_other_accounts(proxy_env):
    port, ustate, _, clock, state_path = proxy_env
    reset_ts = int(clock.now + 3600)
    ustate.next_headers = {
        "anthropic-ratelimit-unified-status": "rejected",
        "anthropic-ratelimit-unified-overage-status": "allowed",
        "anthropic-ratelimit-unified-reset": str(reset_ts),
    }

    # First call sees the overage signal and passes that response through.
    s1, _, _ = _req(port, "POST", "/v1/messages", token="secret-token-A", body=b'{"x":1}')
    assert s1 == 200
    assert len(ustate.calls) == 1

    # Second call for token A is short-circuited locally with synthetic 429;
    # upstream is NOT hit.
    s2, h2, b2 = _req(port, "POST", "/v1/messages", token="secret-token-A", body=b'{"x":2}')
    assert s2 == 429
    assert h2["x-ccswap-guard-blocked"] == "true"
    assert h2["anthropic-ratelimit-unified-status"] == "rejected"
    assert int(h2["retry-after"]) >= 3599
    err = json.loads(b2)
    assert err["error"]["type"] == "rate_limit_error"
    assert "extra usage" in err["error"]["message"].lower()
    assert len(ustate.calls) == 1

    # Non-message endpoints for token A still pass through.
    ustate.next_headers = {}
    s3, _, _ = _req(port, "GET", "/api/oauth/usage", token="secret-token-A")
    assert s3 == 200
    assert len(ustate.calls) == 2

    # Different account (token B) is completely unaffected.
    s4, _, _ = _req(port, "POST", "/v1/messages", token="secret-token-B", body=b'{"x":3}')
    assert s4 == 200
    assert len(ustate.calls) == 3

    # Neither state file nor health endpoint ever leaks raw tokens.
    state_text = state_path.read_text()
    assert "secret-token-A" not in state_text
    assert "secret-token-B" not in state_text
    health = guard.health_check("127.0.0.1", port)
    assert health is not None
    assert health["blockedRequests"] == 1
    assert "secret-token-A" not in json.dumps(health)


def test_threshold_trip_auto_clears_after_reset(proxy_env):
    port, ustate, _, clock, _ = proxy_env
    reset_ts = int(clock.now + 120)
    ustate.next_headers = {
        "anthropic-ratelimit-unified-status": "allowed",
        "anthropic-ratelimit-unified-5h-utilization": "0.99",
        "anthropic-ratelimit-unified-5h-reset": str(reset_ts),
    }

    s1, _, _ = _req(port, "POST", "/v1/messages", token="tok-thresh", body=b"{}")
    assert s1 == 200
    assert len(ustate.calls) == 1

    # Blocked before reset.
    s2, _, _ = _req(port, "POST", "/v1/messages", token="tok-thresh", body=b"{}")
    assert s2 == 429
    assert len(ustate.calls) == 1

    # Advance clock past reset: trip auto-clears and request succeeds.
    clock.now = reset_ts + 5
    ustate.next_headers = {
        "anthropic-ratelimit-unified-status": "allowed",
        "anthropic-ratelimit-unified-5h-utilization": "0.05",
    }
    s3, _, _ = _req(port, "POST", "/v1/messages", token="tok-thresh", body=b"{}")
    assert s3 == 200
    assert len(ustate.calls) == 2


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.10", "::", "example.com"])
def test_refuses_non_loopback_bind(host: str):
    assert guard.is_loopback(host) is False
    with pytest.raises(ValueError, match="non-loopback"):
        guard.serve(host=host, port=8318)


def test_guard_settings_roundtrip(tmp_path: Path):
    assert load_guard_settings(tmp_path) == GuardSettings()
    set_setting(tmp_path, "guard.port", "8419")
    set_setting(tmp_path, "guard.blockExtraUsage", "false")
    set_setting(tmp_path, "guard.blockThreshold", "95")
    cfg = load_guard_settings(tmp_path)
    assert cfg == GuardSettings(port=8419, block_extra_usage=False, block_threshold=95.0)
