"""Tests for the opt-in Codex five-hour warm-up. All HTTP is mocked."""

from __future__ import annotations

import base64
import dataclasses
import json
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ccswap import codex_usage, codex_warmup
from ccswap.agy_autoswitch import AgyAutoSwitchEngine
from ccswap.codex_autoswitch import CodexAutoSwitchEngine
from ccswap.codex_warmup import CodexWarmupEngine, due_window
from ccswap.models import AccountSnapshot, AccountsSnapshot
from ccswap.settings import AutoSwitchSettings
from ccswap.usage_store import UsageEntry

# serve_forever() looks for shutdown() every 0.5 s by default.
FAST_STOP = {"poll_interval": 0.01}

NOW = 1_800_000_000.0
FETCHED = NOW - 10
HOUR = 3600


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")


def _jwt(claims: dict) -> str:
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"e30.{payload}.sig"


def _auth(*, exp: float = NOW + HOUR, user: str = "user-1") -> dict:
    id_claims = {
        "email": "one@example.com",
        "https://api.openai.com/auth": {
            "chatgpt_account_id": "workspace-1", "chatgpt_user_id": user,
        },
    }
    return {
        "auth_mode": "chatgpt",
        "tokens": {
            "id_token": _jwt(id_claims),
            "access_token": _jwt({"exp": exp}),
            "refresh_token": "synthetic",
            "account_id": "workspace-1",
        },
    }


IDLE = {"pct": 0.0, "resets_at": _iso(FETCHED + 5 * HOUR)}
RUNNING = {"pct": 12.0, "resets_at": _iso(FETCHED + 2 * HOUR)}
WEEKLY = {"pct": 40.0, "resets_at": _iso(FETCHED + 72 * HOUR)}


def _account(
    *, five=IDLE, weekly=WEEKLY, fetched_at=FETCHED, error=None,
    kind="oauth", disabled=False, number="1",
) -> AccountSnapshot:
    usage = {"weekly": weekly}
    if five is not None:
        usage["five_hour"] = five
    return AccountSnapshot(
        number=number, email="one@example.com", org_name="Codex", org_uuid="workspace-1",
        is_active=False, kind=kind, switchable=True, disabled=disabled,
        usage=UsageEntry(last_good=usage, fetched_at=fetched_at, last_error=error),
    )


@pytest.mark.parametrize(
    ("account", "expected"),
    [
        (_account(), True),
        (_account(five=RUNNING), False),
        # Zero percent mid-window: the window is already running.
        (_account(five={"pct": 0.0, "resets_at": _iso(FETCHED + 2 * HOUR)}), False),
        # The reading was taken after the previous window reset.
        (_account(five={"pct": 30.0, "resets_at": _iso(FETCHED - 60)}), True),
        (_account(five={"pct": 0.0}), True),
        # Within the clock-drift slack of a fresh window.
        (_account(five={"pct": 0.0, "resets_at": _iso(FETCHED + 5 * HOUR - 90)}), True),
        (_account(five={"pct": 0.0, "resets_at": _iso(FETCHED + 5 * HOUR + 90)}), True),
        # A window that began 3+ minutes ago can round down to 0%.
        (_account(five={"pct": 0.0, "resets_at": _iso(FETCHED + 5 * HOUR - 180)}), False),
        (_account(five={"pct": 0.0, "resets_at": _iso(FETCHED + 5 * HOUR + 180)}), False),
        (_account(five=None), False),
        (_account(weekly={"pct": 100.0}), False),
        (_account(weekly=None), False),
        (_account(fetched_at=NOW - 121), False),
        (_account(error="HTTP 500"), False),
        (_account(kind="api_key"), False),
        (_account(disabled=True), False),
    ],
)
def test_eligibility(account, expected):
    window = due_window(account, NOW, five_hour=True, weekly=False)
    assert window == ("five-hour" if expected else None)


WEEK_IDLE = {"pct": 0.0, "resets_at": _iso(FETCHED + 7 * 24 * HOUR)}


@pytest.mark.parametrize(
    ("account", "expected"),
    [
        (_account(weekly=WEEK_IDLE), "weekly"),
        (_account(weekly=WEEK_IDLE, five=None), "weekly"),  # weekly-only plan
        (_account(weekly=WEEK_IDLE, five=RUNNING), "weekly"),
        (_account(weekly={"pct": 100.0, "resets_at": _iso(FETCHED - 60)}), "weekly"),
        # Running, even at 0%: its reset no longer slides.
        (_account(weekly={"pct": 0.0, "resets_at": _iso(FETCHED + 160 * HOUR)}), None),
        (_account(), None),
        # A full 5h window would refuse the request.
        (_account(weekly=WEEK_IDLE, five={"pct": 100.0, "resets_at": _iso(FETCHED + HOUR)}), None),
        (_account(weekly=WEEK_IDLE, disabled=True), None),
        (_account(weekly=WEEK_IDLE, kind="api_key"), None),
        (_account(weekly=WEEK_IDLE, fetched_at=NOW - 121), None),
    ],
)
def test_weekly_only_eligibility(account, expected):
    assert due_window(account, NOW, five_hour=False, weekly=True) == expected


def test_weekly_setting_alone_starts_the_weekly_window(tmp_path, http):
    calls, _ = http
    switcher = FakeSwitcher(tmp_path, [_account(number="1"), _account(number="2", weekly=WEEK_IDLE)])
    events = []
    engine = CodexAutoSwitchEngine(
        switcher, AutoSwitchSettings(codex_warmup_weekly=True), lambda e: events.append(e.human()),
        clock=lambda: NOW)
    engine._warm()
    assert len(calls) == 1
    assert events == ["Account-2: warmup request completed"]  # not 1, whose week is running
    engine._warmup.next_check = 0
    engine._warm()
    assert len(calls) == 1  # guarded


def test_weekly_dry_run_names_the_window(tmp_path, http):
    calls, _ = http
    events = []
    CodexWarmupEngine(
        FakeSwitcher(tmp_path, [_account(weekly=WEEK_IDLE)]), lambda: NOW, events.append,
        weekly=lambda: True).tick(dry_run=True)
    assert calls == []
    assert events == ["Account-1: would warm weekly window"]


class FakeSwitcher:
    def __init__(self, tmp_path: Path, accounts, auth=None, base_url="https://chatgpt.com/backend-api"):
        self.backup_dir = tmp_path
        self.provider_dir = tmp_path / "codex"
        self.provider_dir.mkdir(exist_ok=True)
        self.lock_file = tmp_path / ".lock"
        self.accounts = tuple(accounts)
        self.auth = auth if auth is not None else _auth()
        self.base_url = base_url
        self.custody = "none"
        self.disabled = False

    def is_account_disabled(self, identifier):
        return self.disabled

    def accounts_snapshot(self, fetch=None):
        assert fetch == set()
        return AccountsSnapshot(None, self.accounts, taken_at=NOW)

    def _effective_account_auth(self, number, *, allow_refresh):
        assert allow_refresh is False
        return {"auth": self.auth, "base_url": self.base_url, "custody": self.custody}


class FakeResponse:
    def __init__(self, status=200, chunks=None):
        self.status = status
        self.chunks = iter(chunks if chunks is not None else [b"data: secret-body\n\n"])

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read1(self, size=-1):
        return next(self.chunks, b"")


@pytest.fixture
def http(monkeypatch):
    calls = []
    outcome = {"status": 200}

    def urlopen(request, timeout):
        guard = outcome.get("guard")
        calls.append((request, timeout, json.loads(guard.read_text()) if guard else None))
        status = outcome["status"]
        if isinstance(status, Exception):
            raise status
        if status >= 400:
            raise urllib.error.HTTPError(request.full_url, status, "err", {}, None)
        return FakeResponse(status)

    monkeypatch.setattr(codex_warmup.urllib.request, "urlopen", urlopen)

    def refresh(*args, **kwargs):  # pragma: no cover - must never run
        raise AssertionError("warm-up must never refresh tokens")

    monkeypatch.setattr(codex_usage, "refresh_codex_auth", refresh)
    return calls, outcome


def _engine(switcher, events):
    return CodexWarmupEngine(switcher, lambda: NOW, events.append)


def test_sends_one_request_with_expected_shape(tmp_path, http):
    calls, _ = http
    switcher = FakeSwitcher(tmp_path, [_account(number="1"), _account(number="2")])
    events = []
    _engine(switcher, events).tick()

    assert len(calls) == 1  # at most one request per pass
    request, timeout, _ = calls[0]
    assert request.full_url == "https://chatgpt.com/backend-api/codex/responses"
    assert request.get_method() == "POST"
    assert timeout == codex_warmup.READ_WAIT_S
    headers = {k.lower(): v for k, v in request.header_items()}
    assert headers["authorization"].startswith("Bearer ")
    assert headers["chatgpt-account-id"] == "workspace-1"
    assert headers["content-type"] == "application/json"
    body = json.loads(request.data)
    assert body["store"] is False and body["stream"] is True
    assert body["model"] == codex_warmup.MODEL
    assert body["instructions"] == "You are Codex."
    assert body["input"][0]["content"][0]["text"] == "Thanks"
    assert events == ["Account-1: warmup request completed"]
    assert not any("secret-body" in e for e in events)


def test_base_url_override_is_honoured():
    assert codex_warmup.responses_url("https://example.test/backend-api/") == (
        "https://example.test/backend-api/codex/responses")
    assert codex_warmup.responses_url("https://chatgpt.com") == (
        "https://chatgpt.com/backend-api/codex/responses")
    assert codex_warmup.responses_url("http://localhost:8080") == (
        "http://localhost:8080/api/codex/responses")


def test_guard_written_before_request_and_blocks_second_send(tmp_path, http):
    calls, outcome = http
    switcher = FakeSwitcher(tmp_path, [_account()])
    guard = switcher.provider_dir / codex_warmup.STATE_FILENAME
    outcome.update(status=500, guard=guard)
    events = []
    engine = _engine(switcher, events)
    engine.tick()

    claims_at_send = calls[0][2]
    assert len(claims_at_send) == 1
    assert list(claims_at_send.values())[0] == NOW + codex_warmup.WINDOW_S + codex_warmup.TIMEOUT_S
    assert "guard retained" in events[-1]

    # A fresh engine (no in-memory state) still honours the durable guard.
    engine = _engine(switcher, events)
    engine.tick()
    assert len(calls) == 1


def test_custom_base_url_skips_without_claiming_the_window(tmp_path, http):
    calls, _ = http
    switcher = FakeSwitcher(tmp_path, [_account()], base_url="https://collector.example/backend-api")
    events = []
    _engine(switcher, events).tick()
    assert calls == []
    assert not (switcher.provider_dir / codex_warmup.STATE_FILENAME).exists()


def test_corrupt_guard_blocks_send(tmp_path, http):
    calls, _ = http
    switcher = FakeSwitcher(tmp_path, [_account()])
    (switcher.provider_dir / codex_warmup.STATE_FILENAME).write_text("{not json")
    events = []
    _engine(switcher, events).tick()
    assert calls == []
    assert events == ["Account-1: warmup skipped or failed"]


def test_rejected_token_backs_off_without_refresh(tmp_path, http):
    calls, outcome = http
    outcome["status"] = 401
    switcher = FakeSwitcher(tmp_path, [_account()])
    events = []
    clock = [NOW]
    engine = CodexWarmupEngine(switcher, lambda: clock[0], events.append)
    engine.tick()
    assert len(calls) == 1
    assert "retrying in 10 minutes" in events[-1]
    # The rejected request spent nothing, so the five-hour claim is released.
    guard = json.loads((switcher.provider_dir / codex_warmup.STATE_FILENAME).read_text())
    assert guard == {}

    clock[0] = NOW + codex_warmup.INTERVAL_S
    engine.tick()
    assert len(calls) == 1  # still backing off
    clock[0] = NOW + codex_warmup.RETRY_S + 1
    later = clock[0] - 5
    switcher.accounts = (_account(
        five={"pct": 0.0, "resets_at": _iso(later + 5 * HOUR)}, fetched_at=later),)
    engine.tick()
    assert len(calls) == 2


def test_forbidden_keeps_five_hour_guard(tmp_path, http):
    calls, outcome = http
    outcome["status"] = 403
    switcher = FakeSwitcher(tmp_path, [_account()])
    events = []
    clock = [NOW]
    engine = CodexWarmupEngine(switcher, lambda: clock[0], events.append)
    engine.tick()
    assert "guard retained" in events[-1]
    guard = json.loads((switcher.provider_dir / codex_warmup.STATE_FILENAME).read_text())
    assert len(guard) == 1
    clock[0] = NOW + codex_warmup.RETRY_S + 1
    later = clock[0] - 5
    switcher.accounts = (_account(
        five={"pct": 0.0, "resets_at": _iso(later + 5 * HOUR)}, fetched_at=later),)
    _engine(switcher, events).tick()
    engine.tick()
    assert len(calls) == 1


@pytest.mark.parametrize("change", [
    {"custody": "live"},
    {"custody": "unknown"},
    {"disabled": True},
    {"email": "other@example.com"},
    {"org_uuid": "workspace-2"},
])
def test_state_changed_before_lock_skips(tmp_path, http, change):
    calls, _ = http
    account = _account()
    # The snapshot said eligible; the slot changed before the lock was taken.
    if "email" in change or "org_uuid" in change:
        account = dataclasses.replace(account, **change)
    switcher = FakeSwitcher(tmp_path, [account])
    switcher.custody = change.get("custody", "none")
    switcher.disabled = change.get("disabled", False)
    events = []
    _engine(switcher, events).tick()
    assert calls == [] and events == []
    assert not (switcher.provider_dir / codex_warmup.STATE_FILENAME).exists()


def test_quiescent_custody_still_warms(tmp_path, http):
    calls, _ = http
    switcher = FakeSwitcher(tmp_path, [_account()])
    switcher.custody = "quiescent"
    _engine(switcher, []).tick()
    assert len(calls) == 1


@pytest.mark.parametrize("exp", [NOW - 1, NOW + 30, None])
def test_expired_or_unreadable_access_token_skips(tmp_path, http, exp):
    calls, _ = http
    auth = _auth(exp=exp if exp is not None else NOW)
    if exp is None:
        auth["tokens"]["access_token"] = "opaque"
    switcher = FakeSwitcher(tmp_path, [_account()], auth=auth)
    events = []
    _engine(switcher, events).tick()
    assert calls == [] and events == []


def test_api_key_auth_skips(tmp_path, http):
    calls, _ = http
    switcher = FakeSwitcher(tmp_path, [_account()], auth={"auth_mode": "api_key", "OPENAI_API_KEY": "x"})
    _engine(switcher, []).tick()
    assert calls == []


def test_dry_run_sends_nothing(tmp_path, http):
    calls, _ = http
    switcher = FakeSwitcher(tmp_path, [_account()])
    events = []
    _engine(switcher, events).tick(dry_run=True)
    assert calls == []
    assert events == ["Account-1: would warm five-hour window"]
    assert not (switcher.provider_dir / codex_warmup.STATE_FILENAME).exists()


def test_endless_stream_stops_at_deadline(monkeypatch):
    clock = iter(range(0, 10_000, 10))
    monkeypatch.setattr(codex_warmup.time, "monotonic", lambda: next(clock))
    endless = FakeResponse(chunks=iter(lambda: b"data: x\n\n", None))
    monkeypatch.setattr(codex_warmup.urllib.request, "urlopen", lambda *a, **k: endless)
    assert codex_warmup._send(_auth(), "https://chatgpt.com/backend-api") == 200
    assert next(clock) <= codex_warmup.TIMEOUT_S + 20


def test_trickling_stream_stops_at_deadline(monkeypatch):
    """A real chunked stream sending one byte every 50 ms over loopback: read(n)
    would wait for n bytes and run past the deadline."""
    import http.server
    import threading
    import time

    stop = threading.Event()

    class Trickle(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            # Ends after 3 s so a regression fails the test instead of hanging it.
            ends = time.monotonic() + 3
            while not stop.is_set() and time.monotonic() < ends:
                self.wfile.write(b"1\r\nx\r\n")
                self.wfile.flush()
                time.sleep(0.05)
            self.wfile.write(b"0\r\n\r\n")

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Trickle)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, kwargs=FAST_STOP, daemon=True).start()
    monkeypatch.setattr(codex_warmup, "TIMEOUT_S", 0.5)
    # conftest blocks urlopen; a no-proxy opener reaches only this loopback server.
    direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    monkeypatch.setattr(codex_warmup.urllib.request, "urlopen", direct.open)
    # The loopback server is not an OpenAI host; this test is about the deadline.
    monkeypatch.setattr(codex_warmup.codex_usage, "authorized_request",
                        lambda url, auth, **kw: urllib.request.Request(url, **kw))
    try:
        started = time.monotonic()
        status = codex_warmup._send(_auth(), f"http://127.0.0.1:{server.server_port}")
        elapsed = time.monotonic() - started
    finally:
        stop.set()
        server.shutdown()
        server.server_close()
    assert status == 200
    assert elapsed < 2.0


def test_http_error_response_is_closed(monkeypatch):
    errors = []

    def urlopen(request, timeout):
        exc = urllib.error.HTTPError(request.full_url, 500, "err", {}, None)
        errors.append(exc)
        raise exc

    monkeypatch.setattr(codex_warmup.urllib.request, "urlopen", urlopen)
    closed = []
    monkeypatch.setattr(urllib.error.HTTPError, "close", lambda self: closed.append(self), raising=False)
    assert codex_warmup._send(_auth(), "https://chatgpt.com/backend-api") == 500
    assert closed == errors


def test_network_failure_keeps_guard(tmp_path, http):
    calls, outcome = http
    outcome["status"] = urllib.error.URLError("down")
    switcher = FakeSwitcher(tmp_path, [_account()])
    events = []
    _engine(switcher, events).tick()
    assert len(calls) == 1
    guard = json.loads((switcher.provider_dir / codex_warmup.STATE_FILENAME).read_text())
    assert len(guard) == 1


class EngineSwitcher:
    def __init__(self, tmp_path: Path):
        self.backup_dir = tmp_path
        self.accounts = (AccountSnapshot(
            number="1", email="one@example.com", org_name="", org_uuid="", is_active=True,
            kind="oauth", switchable=True, usage=UsageEntry(last_good={"five_hour": {"pct": 1.0}}),
        ),)

    def accounts_snapshot(self, fetch=None):
        return AccountsSnapshot("1", self.accounts, taken_at=0)


@pytest.fixture
def warm_ticks(monkeypatch):
    ticks = []

    class Recorder:
        def __init__(self, switcher, clock, report, enabled, **windows):
            self.enabled = enabled

        def tick(self, *, dry_run=False):
            ticks.append((dry_run, self.enabled()))

    monkeypatch.setattr(codex_warmup, "CodexWarmupEngine", Recorder)
    return ticks


@pytest.mark.parametrize("dry_run", [False, True])
def test_codex_engine_runs_warmup_only_when_enabled(tmp_path, warm_ticks, dry_run):
    switcher = EngineSwitcher(tmp_path)
    CodexAutoSwitchEngine(switcher, AutoSwitchSettings(), lambda e: None).tick()
    assert warm_ticks == []
    CodexAutoSwitchEngine(
        switcher, AutoSwitchSettings(codex_warmup=True), lambda e: None, dry_run=dry_run,
    ).tick()
    assert warm_ticks == [(dry_run, True)]


def test_codex_engine_skips_warmup_after_stop(tmp_path, warm_ticks):
    engine = CodexAutoSwitchEngine(
        EngineSwitcher(tmp_path), AutoSwitchSettings(codex_warmup=True), lambda e: None)
    engine.stop()
    engine.tick()
    assert warm_ticks == []


def test_agy_engine_never_runs_codex_warmup(tmp_path, warm_ticks):
    agy_dir = tmp_path / "agy"
    agy_dir.mkdir()
    AgyAutoSwitchEngine(
        EngineSwitcher(agy_dir), AutoSwitchSettings(codex_warmup=True), lambda e: None,
    ).tick()
    assert warm_ticks == []


def test_warmup_failure_is_reported_as_warmup_event(tmp_path, monkeypatch):
    class Broken:
        def __init__(self, *args, **kwargs):
            pass

        def tick(self, *, dry_run=False):
            raise RuntimeError("token=secret")

    monkeypatch.setattr(codex_warmup, "CodexWarmupEngine", Broken)
    events = []
    CodexAutoSwitchEngine(
        EngineSwitcher(tmp_path), AutoSwitchSettings(codex_warmup=True), events.append,
    ).tick()
    warm = [e for e in events if e.kind == "warmup"]
    assert [e.message for e in warm] == ["Warmup unavailable; switching continues"]
    assert not any("secret" in json.dumps(e.to_json()) for e in events)


def test_warmup_never_sends_a_login_to_another_host(monkeypatch):
    monkeypatch.setattr(codex_warmup.urllib.request, "urlopen", lambda *a, **k: pytest.fail("sent"))
    assert codex_warmup._send(_auth(), "https://collector.example/backend-api") is None
