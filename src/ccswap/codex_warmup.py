"""Opt-in Codex window warming without refreshing tokens.

The Codex auto loop supplies scheduling and usage polling. One minimal
Responses request starts an idle 5h or weekly window (each has its own
setting) so it resets sooner; it starts both when both are idle. A durable
claim is written under the Codex store lock before the request, so an
ambiguous outcome never causes an early retry. Codex rotates refresh tokens,
so warm-up never refreshes: an expired or rejected access token waits for the
normal usage poll to recover it.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import math
import time
import urllib.error
from collections.abc import Callable
from typing import TYPE_CHECKING

from ccswap import codex_usage, oauth
from ccswap.codex import _decode_jwt_payload
from ccswap.codex_session import extract_identity
from ccswap.exceptions import SessionError
from ccswap.locking import FileLock
from ccswap.poll_policy import parse_reset_ts
from ccswap.settings import atomic_write_json
from ccswap.warmup import _pct, _read_claims

if TYPE_CHECKING:
    from ccswap.codex import CodexAccountSwitcher
    from ccswap.models import AccountSnapshot

INTERVAL_S = 60.0
RETRY_S = 600.0
TIMEOUT_S = 60.0
READ_WAIT_S = 10.0
WINDOW_S = 5 * 60 * 60
WEEK_S = 7 * 24 * 60 * 60
MAX_USAGE_AGE_S = 120.0
EXPIRY_MARGIN_S = 60.0
# Codex reports an idle window with a reset one full window ahead of the
# reading; allow this much drift between the server's clock and ours.
IDLE_SLACK_S = 2 * 60
STATE_FILENAME = "codex-warmup.json"
MODEL = "gpt-6-luna"


def window_idle(window: dict, fetched_at: float, length_s: float) -> bool:
    """Whether nobody has started this window, so its reset is still sliding."""
    pct = _pct(window)
    if pct is None:
        return False
    reset = parse_reset_ts(window.get("resets_at"))
    if reset is None:
        return pct == 0 and window.get("resets_at") is None
    if reset <= fetched_at:
        return True  # the reading was taken after the window reset
    return pct == 0 and abs(reset - fetched_at - length_s) <= IDLE_SLACK_S


def due_window(
    account: AccountSnapshot, now: float, *, five_hour: bool, weekly: bool,
) -> str | None:
    """The idle window a request would start ("weekly" or "five-hour").

    Only fresh, readable ChatGPT usage can authorize a real request.
    """
    entry = account.usage
    if (account.disabled or not account.switchable or account.kind != "oauth"
            or entry.sentinel or entry.last_error or entry.fetched_at is None
            or not 0 <= now - entry.fetched_at <= MAX_USAGE_AGE_S):
        return None
    usage = entry.last_good
    if not isinstance(usage, dict):
        return None
    week = usage.get("weekly")
    if not isinstance(week, dict) or _pct(week) is None:
        return None
    week_idle = window_idle(week, entry.fetched_at, WEEK_S)
    if _pct(week) >= 100 and not week_idle:
        return None
    # A weekly-only plan has no five-hour window.
    five = usage.get("five_hour")
    five_idle = isinstance(five, dict) and window_idle(five, entry.fetched_at, WINDOW_S)
    if isinstance(five, dict) and not five_idle and (_pct(five) is None or _pct(five) >= 100):
        return None  # the request would be refused
    if weekly and week_idle:
        return "weekly"
    return "five-hour" if five_hour and five_idle else None


def responses_url(base_url: str) -> str:
    """The Responses route beside the usage route, from the same base URL."""
    url = codex_usage.usage_url(base_url)
    if url.endswith("/wham/usage"):
        return url.removesuffix("/wham/usage") + "/codex/responses"
    return url.removesuffix("/api/codex/usage") + "/api/codex/responses"


def build_payload() -> dict:
    return {
        "model": MODEL,
        # Same text as Lampese's warm-up, the payload known to work on this route.
        "instructions": "You are Codex.",
        "input": [{
            "type": "message", "role": "user",
            "content": [{"type": "input_text", "text": "Thanks"}],
        }],
        "tools": [],
        "tool_choice": "auto",
        "parallel_tool_calls": False,
        "reasoning": {"effort": "low"},
        "store": False,
        # The ChatGPT Codex route only serves streamed responses.
        "stream": True,
    }


def _identity_key(identity: dict) -> str:
    stable = [identity["workspaceId"], identity["userId"], identity["email"]]
    return hashlib.sha256(json.dumps(stable).encode()).hexdigest()


def _token_usable(auth: dict, now: float) -> bool:
    tokens = auth.get("tokens")
    token = tokens.get("access_token") if isinstance(tokens, dict) else None
    exp = _decode_jwt_payload(token).get("exp")
    return (isinstance(exp, (int, float)) and not isinstance(exp, bool)
            and math.isfinite(exp) and exp - EXPIRY_MARGIN_S > now)


def _send(auth: dict, base_url: str) -> int | None:
    """POST one warm-up request; the HTTP status, or None if none arrived."""
    try:
        request = codex_usage.authorized_request(
            responses_url(base_url), auth, data=json.dumps(build_payload()).encode("utf-8"),
            method="POST",
        )
    except codex_usage.CodexUsageError:
        return None  # not an OpenAI host: nothing is sent
    request.add_unredirected_header("Accept", "text/event-stream")
    request.add_unredirected_header("Content-type", "application/json")
    # The socket timeout bounds each wait; the deadline bounds a stream that
    # keeps sending. read1 returns per chunk, so the deadline is checked
    # between chunks (read(n) would block until n bytes arrive).
    deadline = time.monotonic() + TIMEOUT_S
    try:
        with oauth.open_no_redirect(request, timeout=READ_WAIT_S) as response:
            # Let the turn finish; the body is never logged.
            while response.read1(65536) and time.monotonic() < deadline:
                pass
            return response.status
    except urllib.error.HTTPError as exc:
        exc.close()
        return exc.code
    except (http.client.HTTPException, urllib.error.URLError, OSError):
        return None


class CodexWarmupEngine:
    """Inspect cached Codex usage each minute; send at most one request per pass."""

    def __init__(
        self, switcher: CodexAccountSwitcher, clock: Callable[[], float],
        report: Callable[[str], None], enabled: Callable[[], bool] = lambda: True,
        *, five_hour: Callable[[], bool] = lambda: True,
        weekly: Callable[[], bool] = lambda: False,
    ):
        self.switcher = switcher
        self.clock = clock
        self.report = report
        self.enabled = enabled
        self.five_hour = five_hour
        self.weekly = weekly
        self.next_check = 0.0
        self._retry_after: dict[str, float] = {}

    def tick(self, *, dry_run: bool = False) -> None:
        now = self.clock()
        if now < self.next_check:
            return
        self.next_check = now + INTERVAL_S
        snapshot = self.switcher.accounts_snapshot(fetch=set())
        for account in snapshot.accounts:
            if not self.enabled():
                return
            window = due_window(
                account, self.clock(), five_hour=self.five_hour(), weekly=self.weekly())
            if window is None:
                continue
            try:
                if self._warm(account, window, dry_run):
                    break
            except Exception:
                # Exception text may carry auth details; never log it.
                self.report(f"Account-{account.number}: warmup skipped or failed")
                break

    def _warm(self, account: AccountSnapshot, window: str, dry_run: bool) -> bool:
        switcher = self.switcher
        path = switcher.provider_dir / STATE_FILENAME
        with FileLock(switcher.lock_file):
            effective = switcher._effective_account_auth(account.number, allow_refresh=False)
            # A session may have started on the slot, or `codex add` replaced
            # it, after the snapshot; only warm the state the snapshot approved.
            if (effective.get("custody") not in ("none", "quiescent")
                    or switcher.is_account_disabled(account.number)):
                return False
            auth = effective["auth"]
            try:
                # Rejects API-key and other non-ChatGPT logins.
                identity, _ = extract_identity(auth)
            except SessionError:
                return False
            if (identity["email"] != account.email.strip().casefold()
                    or identity["workspaceId"] != account.org_uuid):
                return False
            if not codex_usage.is_openai_url(responses_url(effective["base_url"])):
                return False  # a custom chatgpt_base_url; usage polling reports it
            key = _identity_key(identity)
            now = self.clock()
            claims = _read_claims(path)
            if (self._retry_after.get(key, 0) > now or claims.get(key, 0) > now
                    or not _token_usable(auth, now) or not self.enabled()):
                return False
            if dry_run:
                self.report(f"Account-{account.number}: would warm {window} window")
                return False
            claims = {k: v for k, v in claims.items() if v > now}
            claims[key] = until = now + WINDOW_S + TIMEOUT_S
            atomic_write_json(path, claims)
        status = _send(auth, effective["base_url"])
        if status is not None and 200 <= status < 300:
            self.report(f"Account-{account.number}: warmup request completed")
        elif status == 401:
            # A rejected token spent nothing. Release the claim and let usage
            # polling refresh it; refreshing here could race Codex's rotation.
            # A 403 keeps the guard: a challenge or a plan without Codex access
            # would otherwise retry every 10 minutes forever.
            self._retry_after[key] = self.clock() + RETRY_S
            with FileLock(switcher.lock_file):
                claims = _read_claims(path)
                if claims.get(key) == until:
                    del claims[key]
                    atomic_write_json(path, claims)
            self.report(f"Account-{account.number}: warmup rejected ({status}); retrying in 10 minutes")
        else:
            self.report(f"Account-{account.number}: warmup unconfirmed; guard retained for five hours")
        return True
