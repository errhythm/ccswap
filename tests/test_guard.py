"""Tests for the loopback extra-usage guard proxy (guard.py)."""

from __future__ import annotations

import base64
import http.client
import json
import socket
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import pytest

from ccswap import cli, guard, hub, launch_agent
from ccswap.settings import GuardSettings, load_guard_settings, set_setting

# serve_forever() looks for shutdown() every 0.5 s by default.
FAST_STOP = {"poll_interval": 0.01}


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


_TEST_ACCOUNTS = {
    "tok-stream": guard.account_key("stream@example.com"),
    "secret-token-A": guard.account_key("a@example.com"),
    "secret-token-B": guard.account_key("b@example.com"),
    "tok-thresh": guard.account_key("thresh@example.com"),
}


@pytest.fixture(autouse=True)
def _isolate_claude_settings(tmp_path_factory, monkeypatch):
    """Keep the developer's managed and project Claude settings out of the gateway check."""
    root = tmp_path_factory.mktemp("claude-settings")
    monkeypatch.setattr(guard, "_managed_settings_path", lambda: root / "managed-settings.json")
    monkeypatch.chdir(root)


@pytest.fixture
def proxy_env(tmp_path: Path):
    clock = _FakeClock()
    ustate = _UpstreamState()
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), _make_upstream(ustate))
    up_port = upstream.server_address[1]
    t_up = threading.Thread(target=upstream.serve_forever, kwargs=FAST_STOP, daemon=True)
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
        guard.make_handler(
            gstate,
            upstream_url=f"http://127.0.0.1:{up_port}",
            resolve_account=lambda tok: _TEST_ACCOUNTS.get(tok or ""),
        ),
    )
    px_port = proxy.server_address[1]
    t_px = threading.Thread(target=proxy.serve_forever, kwargs=FAST_STOP, daemon=True)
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


def test_overage_header_trips_account_blocks_messages_and_isolates_other_accounts(proxy_env):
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

    # Second call for account A is short-circuited locally with synthetic 429;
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

    # Non-message endpoints for account A still pass through.
    ustate.next_headers = {}
    s3, _, _ = _req(port, "GET", "/api/oauth/usage", token="secret-token-A")
    assert s3 == 200
    assert len(ustate.calls) == 2

    # Different account (account B) is completely unaffected.
    s4, _, _ = _req(port, "POST", "/v1/messages", token="secret-token-B", body=b'{"x":3}')
    assert s4 == 200
    assert len(ustate.calls) == 3

    # Neither state file nor health endpoint ever leaks raw tokens or emails.
    state_text = state_path.read_text()
    assert "secret-token-A" not in state_text
    assert "secret-token-B" not in state_text
    assert "a@example.com" not in state_text
    health = guard.health_check("127.0.0.1", port)
    assert health is not None
    assert health["blockedRequests"] == 1
    assert "secret-token-A" not in json.dumps(health)
    assert "a@example.com" not in json.dumps(health)


def test_threshold_trip_auto_clears_after_reset(proxy_env):
    port, ustate, _, clock, _ = proxy_env
    reset_ts = int(clock.now + 120)
    ustate.next_headers = {
        "anthropic-ratelimit-unified-status": "allowed",
        "anthropic-ratelimit-unified-overage-status": "allowed",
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
        "anthropic-ratelimit-unified-overage-status": "allowed",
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


# --- Regression tests for PR #88 review fixes 1-9 -----------------------------


# 1. Persist and reload guard-state.json at startup in serve() (dropping expired entries).
def test_serve_loads_persisted_state_and_drops_expired_entries(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    clock = _FakeClock()
    state_path = tmp_path / "guard-state.json"

    active_key = guard.account_key("active@example.com")
    expired_key = guard.account_key("expired@example.com")
    persisted = {
        "updatedAt": clock.now,
        "blockExtraUsage": True,
        "blockThreshold": 98.0,
        "forwardedRequests": 7,
        "blockedRequests": 2,
        "trippedAccounts": {
            active_key: {
                "reason": "active paid extra usage",
                "trippedAt": clock.now - 10,
                "resetsAt": clock.now + 3600,
                "maxPct": 99.0,
                "overageStatus": "allowed",
            },
            expired_key: {
                "reason": "old block",
                "trippedAt": clock.now - 7200,
                "resetsAt": clock.now - 60,
                "maxPct": 99.0,
                "overageStatus": "allowed",
            },
        },
    }
    state_path.write_text(json.dumps(persisted), encoding="utf-8")

    # Unit check on GuardState.load() with deterministic clock.
    reloaded = guard.GuardState(state_path=state_path, clock=clock)
    assert reloaded.load() == 1
    assert active_key in reloaded.snapshot()["trippedAccounts"]
    assert expired_key not in reloaded.snapshot()["trippedAccounts"]
    assert reloaded.check_blocked(active_key) is not None
    assert reloaded.check_blocked(expired_key) is None

    # Verify serve() actually loads guard-state.json on startup.
    future_reset = 4_102_444_800.0  # year 2100
    state_path.write_text(
        json.dumps({
            "updatedAt": 1_700_000_000.0,
            "trippedAccounts": {
                active_key: {
                    "reason": "persisted across restart",
                    "trippedAt": 1_700_000_000.0,
                    "resetsAt": future_reset,
                },
                expired_key: {
                    "reason": "expired before restart",
                    "trippedAt": 1_000_000_000.0,
                    "resetsAt": 1_000_000_100.0,
                },
            },
        }),
        encoding="utf-8",
    )

    captured_state: list[guard.GuardState] = []
    real_make_handler = guard.make_handler

    def _capturing_make_handler(state, **kwargs):
        captured_state.append(state)
        return real_make_handler(state, **kwargs)

    class _FakeServer:
        def __init__(self, addr, handler_cls):
            self.addr = addr
            self.handler_cls = handler_cls

        def serve_forever(self):
            return

        def server_close(self):
            return

    with (
        patch.object(guard, "make_handler", side_effect=_capturing_make_handler),
        patch.object(hub, "http_server_class", return_value=_FakeServer),
    ):
        guard.serve("127.0.0.1", 8318, backup_root=tmp_path)

    assert len(captured_state) == 1
    snap = captured_state[0].snapshot()
    assert active_key in snap["trippedAccounts"]
    assert expired_key not in snap["trippedAccounts"]


# 2. Account-keyed blocks survive OAuth token refresh; unmapped tokens are refused.
def test_refreshed_oauth_token_stays_blocked_and_unmapped_token_refused(temp_home: Path, monkeypatch):
    from ccswap import paths

    backup_root = paths.get_backup_root()
    backup_root.mkdir(parents=True, exist_ok=True)
    creds_dir = backup_root / "credentials"
    creds_dir.mkdir(parents=True, exist_ok=True)
    claude_dir = paths.get_claude_config_home()
    claude_dir.mkdir(parents=True, exist_ok=True)

    # Force file backend so CredentialStore reads .enc / .credentials.json cleanly.
    set_setting(backup_root, "credentials.backend", "file")

    # Seed two managed accounts in sequence.json.
    (backup_root / "sequence.json").write_text(
        json.dumps({
            "activeAccountNumber": 1,
            "sequence": [1, 2],
            "accounts": {
                "1": {"email": "alice@example.com", "organizationUuid": "org-1"},
                "2": {"email": "bob@example.com", "organizationUuid": "org-2"},
            },
        }),
        encoding="utf-8",
    )

    def _oauth_json(access_tok: str, refresh_tok: str) -> str:
        return json.dumps({
            "claudeAiOauth": {
                "accessToken": access_tok,
                "refreshToken": refresh_tok,
                "expiresAt": 4_102_444_800_000,
            }
        })

    # Write backup credentials via CredentialStore (matching ccswap's real store layout).
    alice_v1 = _oauth_json("sk-ant-oat01-alice-v1", "sk-ant-ort01-alice-r1")
    bob_v1 = _oauth_json("sk-ant-oat01-bob-v1", "sk-ant-ort01-bob-r1")
    store = guard.CredentialStore(guard._GuardStoreHost(backup_root))
    store._write_account_credentials("1", "alice@example.com", alice_v1)
    store._write_account_credentials("2", "bob@example.com", bob_v1)

    # Set Alice as the active login in .claude.json and .credentials.json.
    paths.get_global_config_path().write_text(
        json.dumps({
            "oauthAccount": {
                "emailAddress": "alice@example.com",
                "organizationUuid": "org-1",
            }
        }),
        encoding="utf-8",
    )
    paths.get_credentials_path().write_text(alice_v1, encoding="utf-8")

    clock = _FakeClock()
    ustate = _UpstreamState()
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), _make_upstream(ustate))
    up_port = upstream.server_address[1]
    threading.Thread(target=upstream.serve_forever, kwargs=FAST_STOP, daemon=True).start()

    state_path = backup_root / "guard-state.json"
    gstate = guard.GuardState(state_path=state_path, clock=clock)
    resolver = guard.AccountTokenResolver(backup_root)
    proxy = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        guard.make_handler(
            gstate,
            upstream_url=f"http://127.0.0.1:{up_port}",
            resolve_account=resolver.resolve,
        ),
    )
    px_port = proxy.server_address[1]
    threading.Thread(target=proxy.serve_forever, kwargs=FAST_STOP, daemon=True).start()

    try:
        # 1) Alice's v1 token trips the account block.
        reset_ts = int(clock.now + 3600)
        ustate.next_headers = {
            "anthropic-ratelimit-unified-status": "rejected",
            "anthropic-ratelimit-unified-overage-status": "allowed",
            "anthropic-ratelimit-unified-reset": str(reset_ts),
        }
        s1, _, _ = _req(px_port, "POST", "/v1/messages", token="sk-ant-oat01-alice-v1", body=b"{}")
        assert s1 == 200
        assert len(ustate.calls) == 1

        # 2) Claude Code refreshes Alice's OAuth token in place to v2.
        alice_v2 = _oauth_json("sk-ant-oat01-alice-v2", "sk-ant-ort01-alice-r2")
        paths.get_credentials_path().write_text(alice_v2, encoding="utf-8")

        # Alice's refreshed v2 token STILL hits the same account block (429, not forwarded).
        s2, h2, _ = _req(px_port, "POST", "/v1/messages", token="sk-ant-oat01-alice-v2", body=b"{}")
        assert s2 == 429
        assert h2["x-ccswap-guard-blocked"] == "true"
        assert len(ustate.calls) == 1

        # 3) Bob's account is unaffected.
        ustate.next_headers = {}
        s3, _, _ = _req(px_port, "POST", "/v1/messages", token="sk-ant-oat01-bob-v1", body=b"{}")
        assert s3 == 200
        assert len(ustate.calls) == 2

        # 4) Unknown token cannot be mapped -> refused with 403, NOT forwarded.
        s4, h4, b4 = _req(px_port, "POST", "/v1/messages", token="sk-ant-oat01-unknown", body=b"{}")
        assert s4 == 403
        assert h4["x-ccswap-guard-refused"] == "true"
        assert "managed ccswap account" in json.loads(b4)["error"]["message"]
        assert len(ustate.calls) == 2

        # 5) Missing auth header -> refused with 403, NOT forwarded.
        s5, h5, _ = _req(px_port, "POST", "/v1/messages", token=None, body=b"{}")
        assert s5 == 403
        assert h5["x-ccswap-guard-refused"] == "true"
        assert len(ustate.calls) == 2

        # 6) Health check requires no token and never leaks tokens or emails.
        health = guard.health_check("127.0.0.1", px_port)
        assert health is not None
        dumped = json.dumps(health) + state_path.read_text()
        assert "alice@example.com" not in dumped
        assert "sk-ant-oat01-alice" not in dumped
    finally:
        proxy.shutdown()
        proxy.server_close()
        upstream.shutdown()
        upstream.server_close()


# 3. Keep the later reset time when an account already has an active block.
def test_existing_block_keeps_later_reset_time(tmp_path: Path):
    clock = _FakeClock()
    gstate = guard.GuardState(state_path=tmp_path / "guard-state.json", clock=clock)
    acct = guard.account_key("alice@example.com")

    reset_7d = clock.now + 7 * 86400
    reset_5h = clock.now + 5 * 3600

    rec_7d = gstate.inspect_response_headers(
        acct,
        {
            "anthropic-ratelimit-unified-status": "allowed",
            "anthropic-ratelimit-unified-overage-status": "allowed",
            "anthropic-ratelimit-unified-7d-utilization": "0.99",
            "anthropic-ratelimit-unified-7d-reset": str(int(reset_7d)),
        },
    )
    assert rec_7d is not None
    assert rec_7d.resets_at == int(reset_7d)

    # Out-of-order response with earlier 5h reset must NOT shrink the 7d block.
    rec_after = gstate.inspect_response_headers(
        acct,
        {
            "anthropic-ratelimit-unified-status": "allowed",
            "anthropic-ratelimit-unified-overage-status": "allowed",
            "anthropic-ratelimit-unified-5h-utilization": "0.99",
            "anthropic-ratelimit-unified-5h-reset": str(int(reset_5h)),
        },
    )
    assert rec_after is not None
    assert rec_after.resets_at == int(reset_7d)
    assert gstate.check_blocked(acct).resets_at == int(reset_7d)

    # Conversely, a later reset extends an earlier block.
    acct2 = guard.account_key("bob@example.com")
    gstate.inspect_response_headers(
        acct2,
        {
            "anthropic-ratelimit-unified-status": "allowed",
            "anthropic-ratelimit-unified-overage-status": "allowed",
            "anthropic-ratelimit-unified-5h-utilization": "0.99",
            "anthropic-ratelimit-unified-5h-reset": str(int(reset_5h)),
        },
    )
    extended = gstate.inspect_response_headers(
        acct2,
        {
            "anthropic-ratelimit-unified-status": "allowed",
            "anthropic-ratelimit-unified-overage-status": "allowed",
            "anthropic-ratelimit-unified-7d-utilization": "0.99",
            "anthropic-ratelimit-unified-7d-reset": str(int(reset_7d)),
        },
    )
    assert extended is not None
    assert extended.resets_at == int(reset_7d)


# 4. Evaluate extra buckets in `limits` returned by parse_unified_ratelimit_headers.
def test_extra_limits_buckets_evaluated_for_threshold(tmp_path: Path):
    clock = _FakeClock()
    gstate = guard.GuardState(state_path=tmp_path / "guard-state.json", clock=clock)
    acct = guard.account_key("fable@example.com")
    fable_reset = int(clock.now + 4 * 86400)

    # 5h and 7d are well below threshold, but model-specific 7d_oi (Fable) is at 99%.
    rec = gstate.inspect_response_headers(
        acct,
        {
            "anthropic-ratelimit-unified-status": "allowed",
            "anthropic-ratelimit-unified-overage-status": "allowed",
            "anthropic-ratelimit-unified-5h-utilization": "0.20",
            "anthropic-ratelimit-unified-7d-utilization": "0.30",
            "anthropic-ratelimit-unified-7d_oi-utilization": "0.99",
            "anthropic-ratelimit-unified-7d_oi-reset": str(fable_reset),
        },
    )
    assert rec is not None
    assert "Fable" in rec.reason
    assert rec.resets_at == fable_reset
    assert rec.max_pct == 99.0


# 5. Apply 98% threshold only when overage status is allowed or allowed_warning.
@pytest.mark.parametrize(
    "overage_status,should_trip",
    [
        ("allowed", True),
        ("allowed_warning", True),
        ("rejected", False),
        (None, False),
    ],
)
def test_threshold_only_applies_when_overage_allowed_or_warning(
    overage_status: str | None, should_trip: bool
):
    clock = _FakeClock()
    gstate = guard.GuardState(clock=clock)
    acct = guard.account_key("overage@example.com")
    headers = {
        "anthropic-ratelimit-unified-status": "allowed",
        "anthropic-ratelimit-unified-5h-utilization": "0.99",
        "anthropic-ratelimit-unified-5h-reset": str(int(clock.now + 600)),
    }
    if overage_status is not None:
        headers["anthropic-ratelimit-unified-overage-status"] = overage_status

    rec = gstate.inspect_response_headers(acct, headers)
    if should_trip:
        assert rec is not None
        assert gstate.check_blocked(acct) is not None
    else:
        assert rec is None
        assert gstate.check_blocked(acct) is None


# 6. Upstream HTTPSConnection honors HTTPS_PROXY / https_proxy / NO_PROXY.
def test_upstream_https_connection_honors_https_proxy_and_no_proxy(monkeypatch):
    for var in ("HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(var, raising=False)
    ctx = ssl.create_default_context()

    # Without proxy -> direct connection to api.anthropic.com:443.
    direct = guard._open_upstream_connection("https", "api.anthropic.com", 443, "api.anthropic.com", ctx)
    assert (direct.host, direct.port) == ("api.anthropic.com", 443)
    assert direct._tunnel_host is None

    # With HTTPS_PROXY (including credentials) -> connects to proxy with set_tunnel.
    monkeypatch.setenv("HTTPS_PROXY", "http://alice:s3cr3t@proxy.corp.local:3128")
    tunneled = guard._open_upstream_connection("https", "api.anthropic.com", 443, "api.anthropic.com", ctx)
    assert (tunneled.host, tunneled.port) == ("proxy.corp.local", 3128)
    assert (tunneled._tunnel_host, tunneled._tunnel_port) == ("api.anthropic.com", 443)
    expected_auth = "Basic " + base64.b64encode(b"alice:s3cr3t").decode("ascii")
    assert tunneled._tunnel_headers["Proxy-Authorization"] == expected_auth

    # Lowercase https_proxy overrides HTTPS_PROXY.
    monkeypatch.setenv("https_proxy", "http://lower.corp.local:8080")
    lower = guard._open_upstream_connection("https", "api.anthropic.com", 443, "api.anthropic.com", ctx)
    assert (lower.host, lower.port) == ("lower.corp.local", 8080)
    assert (lower._tunnel_host, lower._tunnel_port) == ("api.anthropic.com", 443)

    # NO_PROXY matching upstream host bypasses the proxy.
    monkeypatch.setenv("NO_PROXY", "localhost,.anthropic.com")
    bypassed = guard._open_upstream_connection("https", "api.anthropic.com", 443, "api.anthropic.com", ctx)
    assert (bypassed.host, bypassed.port) == ("api.anthropic.com", 443)
    assert bypassed._tunnel_host is None

    # Empty lowercase https_proxy cancels uppercase HTTPS_PROXY.
    monkeypatch.delenv("NO_PROXY")
    monkeypatch.setenv("https_proxy", "")
    cancelled = guard._open_upstream_connection("https", "api.anthropic.com", 443, "api.anthropic.com", ctx)
    assert (cancelled.host, cancelled.port) == ("api.anthropic.com", 443)
    assert cancelled._tunnel_host is None


# 7. Streaming failure after response headers does NOT write a second 502 status line.
def test_streaming_failure_after_headers_does_not_emit_502():
    class _FailingStreamResponse:
        status = 200
        reason = "OK"
        headers = {"Content-Type": "text/event-stream"}

        def __init__(self):
            self._calls = 0

        def getheaders(self):
            return [("Content-Type", "text/event-stream")]

        def read1(self, _n: int) -> bytes:
            self._calls += 1
            if self._calls == 1:
                return b"event: message_start\ndata: {}\n\n"
            raise ConnectionResetError("upstream reset mid-stream")

    class _FakeConn:
        def __init__(self, fail_before_headers: bool):
            self._fail_before = fail_before_headers

        def request(self, *args, **kwargs):
            if self._fail_before:
                raise ConnectionRefusedError("upstream down")

        def getresponse(self):
            return _FailingStreamResponse()

        def close(self):
            pass

    gstate = guard.GuardState()
    handler_cls = guard.make_handler(
        gstate,
        upstream_url="http://127.0.0.1:9999",
        resolve_account=lambda _tok: guard.account_key("s@example.com"),
    )
    proxy = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    px_port = proxy.server_address[1]
    threading.Thread(target=proxy.serve_forever, kwargs=FAST_STOP, daemon=True).start()

    try:
        # Case A: Failure mid-stream after headers -> 200 with initial SSE chunk, NO 502 appended.
        with patch.object(guard, "_open_upstream_connection", return_value=_FakeConn(False)):
            status, _hdrs, raw = _req(px_port, "POST", "/v1/messages", token="tok-ok", body=b"{}")
        assert status == 200
        assert raw == b"event: message_start\ndata: {}\n\n"
        assert b"502" not in raw
        assert b"upstream error" not in raw

        # Case B: Failure before headers -> synthetic 502 JSON.
        with patch.object(guard, "_open_upstream_connection", return_value=_FakeConn(True)):
            status2, _hdrs2, raw2 = _req(px_port, "POST", "/v1/messages", token="tok-ok", body=b"{}")
        assert status2 == 502
        err = json.loads(raw2)
        assert err["error"]["type"] == "api_error"
    finally:
        proxy.shutdown()
        proxy.server_close()


# 8. Refuse to enable guard if ANTHROPIC_BASE_URL points to another gateway.
def test_refuses_conflicting_anthropic_base_url_in_env_and_claude_settings(
    temp_home: Path, monkeypatch, capsys
):
    from ccswap import paths

    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    claude_dir = paths.get_claude_config_home()
    claude_dir.mkdir(parents=True, exist_ok=True)
    claude_settings = claude_dir / "settings.json"

    # Clean environment -> no conflict.
    assert guard.detect_conflicting_base_url("127.0.0.1", 8318) is None

    # Already pointing at the guard itself -> no conflict.
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:8318")
    assert guard.detect_conflicting_base_url("127.0.0.1", 8318) is None
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://[::1]:8318")
    assert guard.detect_conflicting_base_url("::1", 8318) is None

    # Conflicting env var -> refused by guard.serve(), CLI serve, and CLI install.
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://gateway.corp.internal")
    with pytest.raises(ValueError, match="gateway.corp.internal"):
        guard.serve("127.0.0.1", 8318)

    with pytest.raises(SystemExit) as exc_serve:
        cli._guard_command(["serve", "--port", "8318"])
    assert exc_serve.value.code == 1
    assert "gateway.corp.internal" in capsys.readouterr().err

    with patch.object(launch_agent, "install") as mock_install:
        with pytest.raises(SystemExit) as exc_install:
            cli._guard_command(["install", "--port", "8318"])
        assert exc_install.value.code == 1
        mock_install.assert_not_called()
    assert "gateway.corp.internal" in capsys.readouterr().err

    # Clear env var; set conflicting ANTHROPIC_BASE_URL in Claude's settings.json env.
    monkeypatch.delenv("ANTHROPIC_BASE_URL")
    claude_settings.write_text(
        json.dumps({"env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:4000"}}),
        encoding="utf-8",
    )
    conflict = guard.detect_conflicting_base_url("127.0.0.1", 8318)
    assert conflict is not None
    assert conflict[1] == "http://127.0.0.1:4000"
    with pytest.raises(ValueError, match="127.0.0.1:4000"):
        guard.serve("127.0.0.1", 8318)


# 9. IPv6 loopback host uses AF_INET6 server and bracketed URLs everywhere.
def test_ipv6_loopback_uses_ipv6_server_and_brackets_urls(temp_home: Path, monkeypatch, capsys):
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)

    assert hub.http_server_class("::1").address_family == socket.AF_INET6
    assert hub.http_server_class("127.0.0.1").address_family == socket.AF_INET
    assert guard.format_url("::1", 8318) == "http://[::1]:8318"
    assert guard.format_url("[::1]", 8318) == "http://[::1]:8318"
    assert guard.format_url("127.0.0.1", 8318) == "http://127.0.0.1:8318"

    # CLI install prints bracketed IPv6 URL.
    fake_install = {
        "label": launch_agent.GUARD_LABEL,
        "plist": "/tmp/com.ccswap.guard.plist",
        "stderr_log": "/tmp/com.ccswap.guard.err",
    }
    with patch.object(launch_agent, "install", return_value=fake_install):
        with pytest.raises(SystemExit) as exc:
            cli._guard_command(["install", "--host", "::1", "--port", "8318"])
        assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "http://[::1]:8318" in out
    assert "http://::1:8318" not in out

    # CLI status --json reports bracketed IPv6 URL.
    with (
        patch.object(guard, "health_check", return_value=None),
        patch.object(launch_agent, "status", return_value={"installed": False, "loaded": False, "state": None, "pid": None, "plist": ""}),
    ):
        with pytest.raises(SystemExit) as exc:
            cli._guard_command(["status", "--host", "::1", "--port", "8318", "--json"])
        assert exc.value.code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["url"] == "http://[::1]:8318"

    # Real IPv6 AF_INET6 server binds ::1 and responds to health_check("::1", port).
    server_cls = hub.http_server_class("::1")
    try:
        srv = server_cls(
            ("::1", 0),
            guard.make_handler(
                guard.GuardState(),
                resolve_account=lambda _tok: None,
            ),
        )
    except OSError:
        pytest.skip("IPv6 loopback unavailable in this environment")
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, kwargs=FAST_STOP, daemon=True).start()
    try:
        health = guard.health_check("::1", port)
        assert health is not None
        assert health["ok"] is True
    finally:
        srv.shutdown()
        srv.server_close()


def test_unmapped_token_passes_through_non_message_endpoints(proxy_env):
    # Only message POSTs need an account; a login not yet added keeps working elsewhere.
    port, ustate, _, _, _ = proxy_env
    status, hdrs, _ = _req(port, "GET", "/v1/models", token="sk-ant-oat01-unknown")
    assert status == 200
    assert "x-ccswap-guard-refused" not in hdrs
    assert len(ustate.calls) == 1


def test_malformed_chunk_size_returns_400(proxy_env):
    import socket

    port, ustate, _, _, _ = proxy_env
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(
            b"POST /v1/models HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer tok\r\n"
            b"Transfer-Encoding: chunked\r\n\r\nzz\r\nabc\r\n0\r\n\r\n"
        )
        reply = sock.recv(4096)
    assert reply.split(b"\r\n", 1)[0].endswith(b"400 Bad Request")
    assert ustate.calls == []


def _resolver_with_accounts(tmp_path: Path):
    (tmp_path / "sequence.json").write_text(
        json.dumps({
            "activeAccountNumber": 1,
            "accounts": {
                "1": {"email": "alice@example.com", "organizationUuid": "org-1"},
                "2": {"email": "bob@example.com", "organizationUuid": "org-2"},
            },
        }),
        encoding="utf-8",
    )
    return guard.AccountTokenResolver(tmp_path)


def test_resolver_rescans_a_repeated_miss_at_most_once_per_window(tmp_path: Path, monkeypatch):
    resolver = _resolver_with_accounts(tmp_path)
    now = [100.0]
    resolver._clock = lambda: now[0]
    builds: list[int] = []

    def build(previous):
        builds.append(1)
        return {}, resolver._sequence_stat()

    monkeypatch.setattr(resolver, "_build_map", build)
    assert resolver.resolve("stray") is None
    assert resolver.resolve("stray") is None
    assert len(builds) == 1  # a repeated miss inside the window doesn't rescan
    assert resolver.resolve("just-refreshed") is None
    assert len(builds) == 2  # a new token always gets a rescan
    now[0] += guard.MISS_RESCAN_S + 1
    assert resolver.resolve("stray") is None
    assert len(builds) == 3


def test_active_credential_never_remaps_a_backup_token(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace

    resolver = _resolver_with_accounts(tmp_path)
    creds = lambda tok: json.dumps({"claudeAiOauth": {"accessToken": tok, "refreshToken": "r"}})
    backups = {"1": creds("tok-alice"), "2": creds("tok-bob")}
    store = resolver._store
    monkeypatch.setattr(store, "_read_account_credentials", lambda slot, email, cached=False: backups[slot])
    monkeypatch.setattr(store, "_read_previous_backup", lambda slot, email: "")
    active = {"tok": "tok-bob"}
    monkeypatch.setattr(store, "_read_active_credentials", lambda: SimpleNamespace(value=creds(active["tok"])))
    identities = iter([("alice@example.com", "org-1")] * 2)
    monkeypatch.setattr(guard, "_read_active_claude_identity", lambda: next(identities))

    # Mid-switch: .claude.json still says Alice, the Keychain already holds Bob's token.
    new_map, _ = resolver._build_map({})
    assert new_map[guard._token_hash("tok-bob")] == guard.account_key("bob@example.com", "org-2")

    # A token read while the active identity changed is not mapped at all.
    active["tok"] = "tok-new"
    identities = iter([("alice@example.com", "org-1"), ("bob@example.com", "org-2")])
    new_map, _ = resolver._build_map({})
    assert guard._token_hash("tok-new") not in new_map


def test_is_messages_post_normalizes_slashes_and_query():
    assert guard._is_messages_post("POST", "//v1/messages")
    assert guard._is_messages_post("post", "/v1/messages/?beta=true")
    assert not guard._is_messages_post("POST", "/v1/messages/count_tokens")
    assert not guard._is_messages_post("GET", "/v1/messages")


def test_conflicting_base_url_in_project_or_managed_settings(temp_home: Path, tmp_path: Path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    project = tmp_path / "proj"
    (project / ".claude").mkdir(parents=True)
    monkeypatch.chdir(project)
    managed = tmp_path / "managed-settings.json"
    monkeypatch.setattr(guard, "_managed_settings_path", lambda: managed)  # overrides the autouse path
    assert guard.detect_conflicting_base_url("127.0.0.1", 8318) is None

    (project / ".claude" / "settings.local.json").write_text(
        json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://proj-gw.example"}}), encoding="utf-8"
    )
    assert guard.detect_conflicting_base_url("127.0.0.1", 8318)[1] == "https://proj-gw.example"

    (project / ".claude" / "settings.local.json").unlink()
    managed.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://corp-gw.example"}}), encoding="utf-8")
    source, url = guard.detect_conflicting_base_url("127.0.0.1", 8318)
    assert url == "https://corp-gw.example" and str(managed) in source


def test_blocking_off_passes_unknown_tokens_through(proxy_env):
    port, ustate, gstate, _, _ = proxy_env
    gstate.block_extra_usage = False
    status, hdrs, _ = _req(port, "POST", "/v1/messages", token="sk-ant-oat01-unknown", body=b"{}")
    assert status == 200
    assert "x-ccswap-guard-refused" not in hdrs
    assert len(ustate.calls) == 1


def test_resolver_retries_transient_keychain_timeout_and_recovers(tmp_path: Path, monkeypatch):
    import time
    from types import SimpleNamespace

    resolver = _resolver_with_accounts(tmp_path)
    resolver._retry_delay_s = 0.0
    creds = lambda tok: json.dumps({"claudeAiOauth": {"accessToken": tok, "refreshToken": "r"}})
    store = resolver._store
    calls = {"backup": 0, "prev": 0}

    def read_backup(slot, email, failed=None, *, cached=False):
        calls["backup"] += 1
        if calls["backup"] <= 2:
            # Simulate Keychain timeout on the first scan pass setting the 60s cooldown.
            store._keychain_usable_cache = False
            store._keychain_disabled_until = time.monotonic() + 60.0
            store._keychain_op_failed = True
            if failed is not None:
                failed.append(True)
            return ""
        return creds("tok-alice") if slot == "1" else creds("tok-bob")

    def read_prev(slot, email, failed=None):
        calls["prev"] += 1
        if store._keychain_disabled_until > time.monotonic():
            if failed is not None:
                failed.append(True)
            return ""
        return ""

    monkeypatch.setattr(store, "_read_account_credentials", read_backup)
    monkeypatch.setattr(store, "_read_previous_backup", read_prev)
    monkeypatch.setattr(
        store,
        "_read_active_credentials",
        lambda: SimpleNamespace(value=None, degraded=False, keychain_unavailable=False),
    )
    monkeypatch.setattr(guard, "_read_active_claude_identity", lambda: None)

    acct, unavailable = resolver.resolve_detailed("tok-bob")
    assert acct == guard.account_key("bob@example.com", "org-2")
    assert unavailable is False
    # Retry cleared the 60s backoff and ran a second scan immediately.
    assert calls["backup"] == 4


def test_guard_returns_retryable_503_on_unreadable_store_and_recovers_next_request(
    tmp_path: Path, monkeypatch
):
    from types import SimpleNamespace

    ustate = _UpstreamState()
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), _make_upstream(ustate))
    up_port = upstream.server_address[1]
    threading.Thread(target=upstream.serve_forever, kwargs=FAST_STOP, daemon=True).start()

    resolver = _resolver_with_accounts(tmp_path)
    resolver._retry_delay_s = 0.0
    creds = lambda tok: json.dumps({"claudeAiOauth": {"accessToken": tok, "refreshToken": "r"}})
    store = resolver._store
    keychain_down = {"down": True}

    def read_backup(slot, email, failed=None, *, cached=False):
        if keychain_down["down"]:
            if failed is not None:
                failed.append(True)
            return ""
        return creds("tok-alice") if slot == "1" else creds("tok-bob")

    monkeypatch.setattr(store, "_read_account_credentials", read_backup)
    monkeypatch.setattr(store, "_read_previous_backup", lambda slot, email, failed=None: "")
    monkeypatch.setattr(
        store,
        "_read_active_credentials",
        lambda: SimpleNamespace(
            value=None,
            degraded=keychain_down["down"],
            keychain_unavailable=keychain_down["down"],
        ),
    )
    monkeypatch.setattr(guard, "_read_active_claude_identity", lambda: None)

    gstate = guard.GuardState(block_extra_usage=True, block_threshold=98.0)
    proxy = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        guard.make_handler(
            gstate,
            upstream_url=f"http://127.0.0.1:{up_port}",
            resolve_account=resolver.resolve,
        ),
    )
    px_port = proxy.server_address[1]
    threading.Thread(target=proxy.serve_forever, kwargs=FAST_STOP, daemon=True).start()

    try:
        # While Keychain is unreadable -> fail-closed with retryable HTTP 503 (NOT fatal 403).
        s1, h1, b1 = _req(px_port, "POST", "/v1/messages", token="tok-bob", body=b"{}")
        assert s1 == 503
        assert h1["x-ccswap-guard-refused"] == "true"
        assert h1["x-ccswap-guard-reason"] == "credential-store-unavailable"
        assert int(h1["retry-after"]) >= 1
        err1 = json.loads(b1)
        assert err1["error"]["type"] == "api_error"
        assert len(ustate.calls) == 0
        # An API-key-shaped token can't be ruled out as a managed API-key slot
        # while the store is unreadable, so it is held back too, not forwarded.
        s_key, _, _ = _req(px_port, "POST", "/v1/messages", token="sk-ant-api03-maybe-managed", body=b"{}")
        assert s_key == 503
        assert len(ustate.calls) == 0

        # Once Keychain recovers, immediate retry succeeds (negative miss was NOT cached).
        keychain_down["down"] = False
        s2, _, _ = _req(px_port, "POST", "/v1/messages", token="tok-bob", body=b"{}")
        assert s2 == 200
        assert len(ustate.calls) == 1

        # A genuinely unmanaged token while store is healthy still gets HTTP 403.
        s3, h3, b3 = _req(px_port, "POST", "/v1/messages", token="tok-stranger", body=b"{}")
        assert s3 == 403
        assert h3["x-ccswap-guard-refused"] == "true"
        assert "x-ccswap-guard-reason" not in h3
        err3 = json.loads(b3)
        assert err3["error"]["type"] == "permission_error"
        assert len(ustate.calls) == 1
    finally:
        proxy.shutdown()
        proxy.server_close()
        upstream.shutdown()
        upstream.server_close()


def test_read_previous_backup_skips_keychain_during_backoff(tmp_path: Path, monkeypatch):
    import time
    from ccswap import macos_keychain
    from ccswap.credentials import CredentialStore
    from ccswap.models import Platform

    host = guard._GuardStoreHost(tmp_path)
    host.platform = Platform.MACOS
    host.credential_backend = "auto"
    store = CredentialStore(host)
    store._keychain_disabled_until = time.monotonic() + 60.0

    called = {"kc": 0}
    monkeypatch.setattr(
        macos_keychain,
        "get_password",
        lambda *a, **kw: called.__setitem__("kc", called["kc"] + 1),
    )

    failed: list[bool] = []
    assert store._read_previous_backup("1", "a@example.com", failed) == ""
    assert failed == [True]
    assert called["kc"] == 0


def test_read_managed_key_reports_keychain_failure(tmp_path: Path, monkeypatch):
    import subprocess
    from ccswap import credentials
    from ccswap.credentials import CredentialStore

    store = CredentialStore(guard._GuardStoreHost(tmp_path))
    monkeypatch.setattr(credentials, "_active_profile_is_default", lambda: True)
    monkeypatch.setattr(store, "_use_keychain", lambda: True)
    monkeypatch.setattr(store, "_read_global_config", lambda: None)

    def timeout(*a, **kw):
        raise subprocess.TimeoutExpired("security", 5)

    monkeypatch.setattr(store, "_kc_call", timeout)

    failed: list[bool] = []
    assert store._read_managed_key(failed) == ""
    assert failed == [True]
    assert store._read_managed_key() == ""


def test_build_map_marks_degraded_when_managed_key_read_fails(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace

    (tmp_path / "sequence.json").write_text(
        json.dumps({
            "activeAccountNumber": 1,
            "accounts": {
                "1": {"email": "key@example.com", "organizationUuid": "", "kind": "api_key"},
            },
        }),
        encoding="utf-8",
    )
    resolver = guard.AccountTokenResolver(tmp_path)
    store = resolver._store
    old_key = "sk-ant-api03-old"
    monkeypatch.setattr(
        store, "_read_account_credentials", lambda slot, email, failed=None, *, cached=False: ""
    )
    monkeypatch.setattr(
        store, "_read_previous_backup", lambda slot, email, failed=None: old_key
    )
    monkeypatch.setattr(
        store,
        "_read_active_credentials",
        lambda: SimpleNamespace(value=None, degraded=False, keychain_unavailable=False),
    )
    monkeypatch.setattr(guard, "_read_active_claude_identity", lambda: None)
    managed_down = {"down": True}

    def read_managed(failed=None):
        if managed_down["down"]:
            if failed is not None:
                failed.append(True)
            return ""
        return "sk-ant-api03-current"

    monkeypatch.setattr(store, "_read_managed_key", read_managed)

    resolver._build_map({})
    assert resolver._last_build_degraded is True

    managed_down["down"] = False
    new_map, _ = resolver._build_map({})
    assert resolver._last_build_degraded is False
    assert guard._token_hash("sk-ant-api03-current") in new_map


def test_reset_transient_keychain_backoff_respects_file_mode_pin(tmp_path: Path):
    import time

    resolver = _resolver_with_accounts(tmp_path)
    store = resolver._store

    # Transient failure -> cleared.
    store._keychain_usable_cache = False
    store._keychain_disabled_until = time.monotonic() + 60.0
    store._keychain_op_failed = True
    resolver._reset_transient_keychain_backoff()
    assert store._keychain_usable_cache is None
    assert store._keychain_disabled_until == 0.0
    assert store._keychain_op_failed is False

    # Explicit file-mode pin -> never cleared.
    store._file_mode_is_ours = True
    store._keychain_usable_cache = False
    resolver._reset_transient_keychain_backoff()
    assert store._keychain_usable_cache is False


def test_session_keychain_failure_arms_shared_backoff_for_the_scan(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace

    from ccswap import session
    from ccswap.exceptions import CredentialReadError

    (tmp_path / "sequence.json").write_text(
        json.dumps({
            "activeAccountNumber": 1,
            "accounts": {
                str(i): {"email": f"u{i}@example.com", "organizationUuid": f"org-{i}"}
                for i in range(1, 5)
            },
        }),
        encoding="utf-8",
    )
    resolver = guard.AccountTokenResolver(tmp_path)
    resolver._retry_delay_s = 0.0
    store = resolver._store
    sdir = tmp_path / "profile"
    sdir.mkdir()

    monkeypatch.setattr(
        store, "_read_account_credentials", lambda slot, email, failed=None, *, cached=False: ""
    )
    monkeypatch.setattr(store, "_read_previous_backup", lambda slot, email, failed=None: "")
    monkeypatch.setattr(
        store,
        "_read_active_credentials",
        lambda: SimpleNamespace(value=None, degraded=False, keychain_unavailable=False),
    )
    monkeypatch.setattr(store, "_keychain_platform", lambda: True)
    monkeypatch.setattr(guard, "_read_active_claude_identity", lambda: None)
    monkeypatch.setattr(session, "session_dir_for", lambda root, slot, email: sdir)
    monkeypatch.setattr(session, "session_identity_drifted", lambda *a: False)
    reads = {"n": 0}

    def stalled(*a, **kw):
        reads["n"] += 1
        raise CredentialReadError("keychain timed out")

    monkeypatch.setattr(session, "read_config_dir_credentials", stalled)

    acct, unavailable = resolver.resolve_detailed("tok-unknown")
    assert acct is None
    assert unavailable is True
    # One stalled session read per scan (initial + one retry), not one per profile.
    assert reads["n"] == 2


def test_unmapped_api_key_is_forwarded_and_unmapped_oauth_token_refused(proxy_env, caplog):
    port, ustate, gstate, _, _ = proxy_env
    api_key = "sk-ant-api03-unmanaged-project-key"
    with caplog.at_level("INFO", logger="ccswap.guard"):
        s1, h1, _ = _req(port, "POST", "/v1/messages", token=api_key, body=b"{}")
        s2, _, _ = _req(port, "POST", "/v1/messages", token=api_key, body=b"{}")
    assert (s1, s2) == (200, 200)
    assert "x-ccswap-guard-refused" not in h1
    assert [c[2] for c in ustate.calls] == [f"Bearer {api_key}"] * 2
    assert gstate.forwarded_requests == 2
    forwarded_logs = [r for r in caplog.records if "API key" in r.getMessage()]
    assert len(forwarded_logs) == 1
    assert forwarded_logs[0].levelname == "INFO"
    assert api_key not in caplog.text

    s3, h3, _ = _req(port, "POST", "/v1/messages", token="sk-ant-oat01-unregistered", body=b"{}")
    assert s3 == 403
    assert h3["x-ccswap-guard-refused"] == "true"
    assert len(ustate.calls) == 2


def test_active_identity_change_mid_scan_returns_503_then_resolves(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace

    ustate = _UpstreamState()
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), _make_upstream(ustate))
    up_port = upstream.server_address[1]
    threading.Thread(target=upstream.serve_forever, kwargs=FAST_STOP, daemon=True).start()

    resolver = _resolver_with_accounts(tmp_path)
    resolver._retry_delay_s = 0.0
    creds = lambda tok: json.dumps({"claudeAiOauth": {"accessToken": tok, "refreshToken": "r"}})
    store = resolver._store
    backups = {"1": creds("tok-alice"), "2": creds("tok-bob-old")}
    monkeypatch.setattr(
        store, "_read_account_credentials", lambda slot, email, failed=None, *, cached=False: backups[slot]
    )
    monkeypatch.setattr(store, "_read_previous_backup", lambda slot, email, failed=None: "")
    monkeypatch.setattr(
        store,
        "_read_active_credentials",
        lambda: SimpleNamespace(value=creds("tok-bob-new"), degraded=False, keychain_unavailable=False),
    )
    alice, bob = ("alice@example.com", "org-1"), ("bob@example.com", "org-2")
    switching = {"on": True, "reads": 0}

    def identity():
        # Mid-switch, .claude.json flips between reads; afterwards it settles on Bob.
        switching["reads"] += 1
        if switching["on"]:
            return alice if switching["reads"] % 2 else bob
        return bob

    monkeypatch.setattr(guard, "_read_active_claude_identity", identity)

    gstate = guard.GuardState(block_extra_usage=True, block_threshold=98.0)
    proxy = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        guard.make_handler(
            gstate,
            upstream_url=f"http://127.0.0.1:{up_port}",
            resolve_account=resolver.resolve,
        ),
    )
    px_port = proxy.server_address[1]
    threading.Thread(target=proxy.serve_forever, kwargs=FAST_STOP, daemon=True).start()
    try:
        s1, h1, _ = _req(px_port, "POST", "/v1/messages", token="tok-bob-new", body=b"{}")
        assert s1 == 503
        assert int(h1["retry-after"]) >= 1
        assert ustate.calls == []

        switching["on"] = False
        s2, _, _ = _req(px_port, "POST", "/v1/messages", token="tok-bob-new", body=b"{}")
        assert s2 == 200
        assert len(ustate.calls) == 1
    finally:
        proxy.shutdown()
        proxy.server_close()
        upstream.shutdown()
        upstream.server_close()


def _write_settings(path: Path, base_url: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": base_url}}), encoding="utf-8")


def _coverage(config_home: Path, env: dict[str, str] | None = None) -> dict:
    return guard.coverage_report(
        "127.0.0.1", 8318, env=env or {}, claude_config_home=config_home,
        launch_agents_dir=config_home / "no-launch-agents",
    )


def test_coverage_reports_routed_from_settings_or_settings_local(tmp_path: Path):
    _write_settings(tmp_path / "settings.json", "http://127.0.0.1:8318")
    cov = _coverage(tmp_path)
    assert cov["routing"] == "routed"
    assert cov["baseUrl"] == "http://127.0.0.1:8318"

    (tmp_path / "settings.json").unlink()
    _write_settings(tmp_path / "settings.local.json", "http://localhost:8318")
    cov = _coverage(tmp_path)
    assert cov["routing"] == "routed"
    assert "settings.local.json" in cov["source"]


def test_coverage_reports_not_routed_and_conflict(tmp_path: Path):
    cov = _coverage(tmp_path)
    assert cov["routing"] == "not-routed"
    assert cov["baseUrl"] is None

    _write_settings(tmp_path / "settings.json", "https://gateway.corp.internal")
    cov = _coverage(tmp_path)
    assert cov["routing"] == "conflict"
    assert cov["baseUrl"] == "https://gateway.corp.internal"
    # Same answer the install-time check gives for this file.
    assert guard.detect_conflicting_base_url(
        "127.0.0.1", 8318, env={}, claude_config_home=tmp_path
    ) == (cov["source"], cov["baseUrl"])


def test_coverage_reports_shell_override_over_routed_settings(tmp_path: Path):
    _write_settings(tmp_path / "settings.json", "http://127.0.0.1:8318")
    cov = _coverage(tmp_path, env={"ANTHROPIC_BASE_URL": "https://elsewhere.example"})
    assert cov["routing"] == "routed"
    assert cov["shellOverride"] == "https://elsewhere.example"
    assert _coverage(tmp_path, env={"ANTHROPIC_BASE_URL": "http://127.0.0.1:8318"})["shellOverride"] is None


def test_coverage_uses_the_shell_value_when_settings_are_unset(tmp_path: Path):
    cov = _coverage(tmp_path, env={"ANTHROPIC_BASE_URL": "http://127.0.0.1:8318"})
    assert cov["routing"] == "routed"
    assert cov["source"] == "environment variable ANTHROPIC_BASE_URL"
    assert cov["shellOverride"] is None

    cov = _coverage(tmp_path, env={"ANTHROPIC_BASE_URL": "https://elsewhere.example"})
    assert cov["routing"] == "conflict"
    assert cov["baseUrl"] == "https://elsewhere.example"
    assert cov["shellOverride"] is None


def test_malformed_base_url_port_is_a_bypass_not_a_crash(tmp_path: Path):
    assert guard._is_guard_url("http://localhost:bad", "127.0.0.1", 8318) is False
    agents = tmp_path / "agents"
    _write_plist(
        agents, "com.example.badurl",
        ProgramArguments=["/usr/local/bin/claude", "-p", "hi"],
        EnvironmentVariables={"ANTHROPIC_BASE_URL": "http://localhost:bad"},
    )
    findings = guard.scan_launch_agents(agents, "127.0.0.1", 8318)
    assert [f["bypass"] for f in findings] == ["sets ANTHROPIC_BASE_URL=http://localhost:bad"]
    _write_settings(tmp_path / "settings.json", "http://localhost:bad")
    assert _coverage(tmp_path)["routing"] == "conflict"


def _write_plist(directory: Path, label: str, **fields) -> None:
    import plistlib

    directory.mkdir(parents=True, exist_ok=True)
    with (directory / f"{label}.plist").open("wb") as fh:
        plistlib.dump({"Label": label, **fields}, fh)


def test_launch_agent_scan_flags_direct_claude_and_bypasses(tmp_path: Path):
    agents = tmp_path / "LaunchAgents"
    _write_plist(agents, "com.x.tincan", ProgramArguments=[
        "/usr/local/bin/tincan", "watch", "--claude", "/Users/x/.local/bin/claude",
    ])
    _write_plist(agents, "com.x.osc-status", ProgramArguments=[
        "/bin/zsh", "-lc", "cd ~/work && claude -p '/osc-status' --model opus",
    ])
    _write_plist(agents, "com.x.auto", ProgramArguments=[
        "/bin/zsh", "-lc", '"$HOME/bin/claude-auto" -p "/osc-status"',
    ])
    _write_plist(agents, "com.x.gateway", ProgramArguments=[
        "/bin/zsh", "-lc", '"$HOME/bin/claude-auto" -p hi',
    ], EnvironmentVariables={"ANTHROPIC_BASE_URL": "https://gw.example"})
    _write_plist(agents, "com.x.nosettings", ProgramArguments=[
        "/bin/zsh", "-lc", "ccswap run -- -p hi --setting-sources \"\"",
    ])
    _write_plist(agents, "com.x.disabled", Disabled=True, ProgramArguments=["/opt/bin/claude", "-p", "x"])
    (agents / "com.x.broken.plist").write_bytes(b"not a plist \x00\x01")
    _write_plist(agents, "com.x.unrelated", ProgramArguments=["/usr/bin/true"])
    _write_plist(agents, "com.x.other-gateway", ProgramArguments=["/opt/bin/proxy-daemon"],
                 EnvironmentVariables={"ANTHROPIC_BASE_URL": "https://gw.example"})

    found = {a["label"]: a for a in guard.scan_launch_agents(agents)}
    assert set(found) == {"com.x.tincan", "com.x.osc-status", "com.x.gateway", "com.x.nosettings"}
    assert found["com.x.tincan"]["noAutoPick"] is True
    assert found["com.x.osc-status"]["noAutoPick"] is True
    assert found["com.x.gateway"]["noAutoPick"] is False
    assert "https://gw.example" in found["com.x.gateway"]["bypass"]
    assert found["com.x.nosettings"]["noAutoPick"] is False
    assert "--setting-sources" in found["com.x.nosettings"]["bypass"]
    assert found["com.x.tincan"]["bypass"] is None
    assert found["com.x.tincan"]["plist"].endswith("com.x.tincan.plist")


def _status_health() -> dict:
    return {
        "ok": True, "blockExtraUsage": True, "blockThreshold": 98.0,
        "forwardedRequests": 3, "blockedRequests": 0, "trippedAccounts": {},
    }


def _run_status(argv: list[str]) -> int:
    svc = {"installed": True, "loaded": True, "state": "running", "pid": 42, "plist": ""}
    with (
        patch.object(guard, "health_check", return_value=_status_health()),
        patch.object(launch_agent, "status", return_value=svc),
        pytest.raises(SystemExit) as exc,
    ):
        cli._guard_command(["status", "--port", "8318", *argv])
    return exc.value.code


def test_guard_status_text_shows_threshold_and_what_to_set(temp_home: Path, monkeypatch, capsys):
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    assert _run_status([]) == 0
    out = capsys.readouterr().out
    assert "threshold=98%" in out
    assert "not routed" in out
    assert '"ANTHROPIC_BASE_URL": "http://127.0.0.1:8318"' in out
    assert str(temp_home / ".claude" / "settings.json") in out


def test_guard_status_json_keeps_keys_and_adds_coverage(temp_home: Path, monkeypatch, capsys):
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    _write_settings(temp_home / ".claude" / "settings.json", "http://127.0.0.1:8318")
    assert _run_status(["--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert {"url", "healthy", "health", "service"} <= set(payload)
    assert payload["health"]["blockThreshold"] == 98.0
    assert payload["coverage"]["routing"] == "routed"
    assert payload["coverage"]["launchAgents"] == []
