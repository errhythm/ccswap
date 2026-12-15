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
import select
import signal
import stat
import subprocess
import sys
import threading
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

try:  # POSIX only.
    import termios
except ImportError:  # pragma: no cover - exercised on Windows
    termios = None  # type: ignore[assignment]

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
WATCH_HEARTBEAT_S = 2.0
WATCH_HEARTBEAT_TIMEOUT_S = 10.0
WATCH_STATUS_TIMEOUT_S = 35.0
WATCH_KILL_GRACE_S = 10.0
WATCH_MAX_STATUS_FAILURES = 3
_LOCK_TIMEOUT_S = 30.0
_MAX_KEY_FILE_BYTES = 65536
_TS_EPSILON_S = 1e-6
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
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_EXPORT_PREFIX_RE = re.compile(r"^export\s+(.+)$")
_LC_ENV_RE = re.compile(r"^LC_[A-Z0-9_]+$")
_ALLOWED_KEY_ENV_NAMES = frozenset(
    {"GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENERATIVE_AI_API_KEY", CREDIT_KEY_ENV}
)
_PROXY_ENV_NAMES = frozenset(
    {"HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "no_proxy", "all_proxy"}
)
# Only non-secret runtime environment variables are forwarded to an isolated
# credit-key OpenCode child. Any provider API key, token, secret, loader hook,
# or config override is omitted by default.
_SAFE_CHILD_ENV_EXACT = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "TERM",
        "COLORTERM",
        "NO_COLOR",
        "FORCE_COLOR",
        "CLICOLOR",
        "CLICOLOR_FORCE",
        "LANG",
        "LANGUAGE",
        "TZ",
        "TMPDIR",
        "TMP",
        "TEMP",
        "PWD",
        "SHLVL",
        "EDITOR",
        "VISUAL",
        "PAGER",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "NODE_EXTRA_CA_CERTS",
        "CURL_CA_BUNDLE",
        *_PROXY_ENV_NAMES,
        "OPENCODE_CLIENT",
        "OPENCODE_SERVER_USERNAME",
        "OPENCODE_SERVER_PASSWORD",
    }
)
_FORBIDDEN_CHILD_ENV_NAMES = frozenset(
    {
        "OPENCODE_CONFIG",
        "OPENCODE_CONFIG_CONTENT",
        CREDIT_KEY_ENV,
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GOOGLE_GENERATIVE_AI_API_KEY",
    }
)
_CHILD_GUARDIAN_CODE = """
import contextlib, os, select, signal, subprocess, sys, time
try:
    import termios
except ImportError:
    termios = None

meta_fd = None
lock_fd = None
argv = sys.argv[1:]
while argv and argv[0].startswith("--"):
    opt = argv.pop(0)
    if opt.startswith("--meta-fd="):
        meta_fd = int(opt.split("=", 1)[1])
    elif opt.startswith("--lock-fd="):
        lock_fd = int(opt.split("=", 1)[1])
    else:
        break

read_fd = int(argv[0])
hb_timeout = max(0.05, float(argv[1]))
grace_s = max(0.05, float(argv[2]))
cmd = argv[3:]

# Never leak guardian control or live-lock descriptors into the child tree.
for _fd in (read_fd, meta_fd, lock_fd):
    if _fd is not None:
        with contextlib.suppress(OSError):
            os.set_inheritable(_fd, False)

stop_sig = [None]

def _on_sig(signum, _frame):
    if stop_sig[0] is None:
        stop_sig[0] = signum

for _s in (
    signal.SIGTERM,
    signal.SIGINT,
    signal.SIGHUP,
    getattr(signal, "SIGQUIT", None),
    getattr(signal, "SIGTSTP", None),
):
    if _s is not None:
        with contextlib.suppress(ValueError, OSError):
            signal.signal(_s, _on_sig)

proc = None
pgid = 0
previous_fg = None
saved_termios = None

def _kill_group(sig):
    if pgid > 0 and pgid != os.getpgrp():
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(pgid, sig)
    elif proc is not None:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            proc.send_signal(sig)

def _pgid_alive():
    if pgid <= 0 or pgid == os.getpgrp():
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return False

def _ensure_pgid_dead():
    if not _pgid_alive():
        return
    _kill_group(signal.SIGKILL)
    kill_deadline = time.monotonic() + 2.0
    while _pgid_alive() and time.monotonic() < kill_deadline:
        time.sleep(0.02)
        if _pgid_alive():
            _kill_group(signal.SIGKILL)

def _terminate_tree(initial_sig):
    sig = signal.SIGTERM if initial_sig in (None, getattr(signal, "SIGTSTP", None)) else initial_sig
    _kill_group(sig)
    if sig != signal.SIGKILL and hasattr(signal, "SIGCONT"):
        _kill_group(signal.SIGCONT)
    deadline = time.monotonic() + grace_s
    while proc is not None and proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.02)
    if proc is not None and proc.poll() is None:
        _kill_group(signal.SIGKILL)
        with contextlib.suppress(OSError):
            proc.wait()
    _ensure_pgid_dead()

last_beat = time.monotonic()
try:
    try:
        if meta_fd is not None:
            def _report_pgid():
                try:
                    os.write(meta_fd, f"pgid:{os.getpid()}\\n".encode("ascii"))
                finally:
                    os.close(meta_fd)
            proc = subprocess.Popen(
                cmd,
                close_fds=True,
                process_group=0,
                pass_fds=(meta_fd,),
                preexec_fn=_report_pgid,
            )
        else:
            proc = subprocess.Popen(cmd, close_fds=True, process_group=0)
    except OSError as exc:
        if meta_fd is not None:
            with contextlib.suppress(OSError):
                os.write(meta_fd, b"failed\\n")
        print(f"ccswap opencode-ultra run: cannot start {cmd[0]}: {exc}", file=sys.stderr)
        sys.exit(127)
    if meta_fd is not None:
        with contextlib.suppress(OSError):
            os.close(meta_fd)
        meta_fd = None

    pgid = proc.pid

    # Only borrow the terminal from our foreground supervisor. A background
    # command must never take it from the shell or another foreground job.
    supervisor = None
    if os.isatty(0):
        try:
            foreground = os.tcgetpgrp(0)
            supervisor = os.getpgid(os.getppid())
        except OSError:
            supervisor = None  # stdin may be a tty without being our controlling terminal
        else:
            # The guardian is in a separate background process group.
            signal.signal(signal.SIGTTOU, signal.SIG_IGN)
            if foreground == supervisor:
                if termios is not None:
                    with contextlib.suppress(OSError, termios.error):
                        saved_termios = termios.tcgetattr(0)
                try:
                    os.tcsetpgrp(0, pgid)
                except OSError:
                    if proc.poll() is None:
                        raise
                else:
                    previous_fg = foreground
                    # A fast child may already be stopped on its first read.
                    _kill_group(signal.SIGCONT)

    # Job control. The child runs in its own process group, so the shell never
    # sees it stop (Ctrl+Z, or a read while backgrounded). Pass a stop holding
    # the terminal up to the supervisor's job, and resume the child once the
    # shell gives that job the terminal again (fg).
    try:
        job_control = supervisor is not None and supervisor != os.getsid(0)
    except OSError:
        job_control = False
    child_stopped = False
    awaiting_shell = False

    def _on_child_stopped():
        global previous_fg, saved_termios, child_stopped, awaiting_shell, last_beat
        try:
            fg = os.tcgetpgrp(0)
        except OSError:
            return
        if fg == pgid:
            if not job_control:
                # No shell job to suspend (the supervisor shares the session
                # leader's group); resume instead of freezing the terminal.
                _kill_group(signal.SIGCONT)
                child_stopped = False
                return
            _kill_group(signal.SIGSTOP)  # OpenCode stops only itself; stop its tools too
            os.tcsetpgrp(0, supervisor)
            if saved_termios is not None and termios is not None:
                with contextlib.suppress(OSError, termios.error):
                    termios.tcsetattr(0, termios.TCSANOW, saved_termios)
            awaiting_shell = True
            with contextlib.suppress(OSError):
                os.killpg(supervisor, signal.SIGSTOP)
            # Drop beats sent before the stop, so the next one means fg or bg ran.
            while select.select([read_fd], [], [], 0)[0] and os.read(read_fd, 4096):
                pass
        elif fg != supervisor:
            awaiting_shell = False  # the shell has taken the terminal back
        elif not awaiting_shell:
            if termios is not None:
                with contextlib.suppress(OSError, termios.error):
                    saved_termios = termios.tcgetattr(0)
            os.tcsetpgrp(0, pgid)
            previous_fg = supervisor
            _kill_group(signal.SIGCONT)
            child_stopped = False
            last_beat = time.monotonic()

    while True:
        if proc.returncode is None and hasattr(os, "WUNTRACED"):
            try:
                wpid, status = os.waitpid(proc.pid, os.WNOHANG | os.WUNTRACED | os.WCONTINUED)
            except ChildProcessError:
                wpid = 0
            if wpid:
                if os.WIFSTOPPED(status):
                    child_stopped = True
                elif os.WIFCONTINUED(status):
                    child_stopped = False
                else:
                    proc.returncode = os.waitstatus_to_exitcode(status)
        if child_stopped and supervisor is not None:
            with contextlib.suppress(OSError):
                _on_child_stopped()
        rc = proc.poll()
        if rc is not None:
            if _pgid_alive():
                _kill_group(signal.SIGTERM)
                if hasattr(signal, "SIGCONT"):
                    _kill_group(signal.SIGCONT)
                deadline = time.monotonic() + min(0.5, grace_s)
                while _pgid_alive() and time.monotonic() < deadline:
                    time.sleep(0.02)
                _ensure_pgid_dead()
            sys.exit(rc if rc >= 0 else 128 + (-rc))
        if stop_sig[0] is not None:
            _terminate_tree(stop_sig[0])
            sys.exit(128 + stop_sig[0])
        remaining = hb_timeout - (time.monotonic() - last_beat)
        # A stopped child spends nothing, and a suspended supervisor cannot beat.
        if remaining <= 0 and not child_stopped:
            _terminate_tree(signal.SIGTERM)
            sys.exit(3)
        try:
            ready, _, _ = select.select([read_fd], [], [], 0.05 if child_stopped else min(0.05, remaining))
        except (InterruptedError, OSError):
            ready = []
        if ready:
            try:
                chunk = os.read(read_fd, 4096)
            except OSError:
                chunk = b""
            if not chunk:
                _terminate_tree(signal.SIGTERM)
                sys.exit(3)
            last_beat = time.monotonic()
            awaiting_shell = False
finally:
    with contextlib.suppress(OSError):
        os.close(read_fd)
    if meta_fd is not None:
        with contextlib.suppress(OSError):
            os.close(meta_fd)
    if proc is not None and (proc.poll() is None or _pgid_alive()):
        _terminate_tree(signal.SIGTERM)
    if previous_fg is not None:
        with contextlib.suppress(OSError):
            if os.tcgetpgrp(0) == pgid:
                os.tcsetpgrp(0, previous_fg)
                if saved_termios is not None and termios is not None:
                    with contextlib.suppress(OSError, termios.error):
                        termios.tcsetattr(0, termios.TCSANOW, saved_termios)
    if lock_fd is not None:
        # Close without flock(LOCK_UN) so the shared lock remains held if the
        # supervisor still holds its own descriptor, and releases once both close.
        with contextlib.suppress(OSError):
            os.close(lock_fd)
""".strip()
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


class _CandidateKeyFileError(GeminiCreditError):
    """Candidate-local key file failure isolated by automatic pick, fatal on explicit use."""


class _SupervisorStop(BaseException):
    """Internal control-flow signal raised when the watchdog supervisor is asked to stop."""

    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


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
    """Read one Gemini API key from a single-entry key file.

    Accepts either a bare key line or one supported Gemini dotenv assignment
    (``GEMINI_API_KEY``, ``GOOGLE_API_KEY``, ``GOOGLE_GENERATIVE_AI_API_KEY``,
    or ``GEMINI_CREDIT_KEY``, optionally prefixed with ``export``). Unrelated
    dotenv variables and multi-entry files are rejected.
    """
    try:
        if not path.is_file():
            raise GeminiCreditError(f"Key file not found: {path}")
        st = path.stat()
        if not stat.S_ISREG(st.st_mode):
            raise GeminiCreditError(f"Key file is not a regular file: {path}")
        if st.st_size > _MAX_KEY_FILE_BYTES:
            raise GeminiCreditError(f"Key file {path} is too large to be a single API key")
        raw_bytes = path.read_bytes()
    except OSError as exc:
        raise GeminiCreditError(f"Cannot read key file {path}: {exc.strerror or type(exc).__name__}") from None
    if b"\x00" in raw_bytes:
        raise GeminiCreditError(f"Key file {path} does not hold a plausible API key")
    raw = raw_bytes.decode("utf-8", errors="replace")
    entries = [line.strip() for line in raw.splitlines() if line.strip() and not line.strip().startswith("#")]
    if not entries:
        raise GeminiCreditError(f"Key file {path} is empty")
    if len(entries) > 1:
        raise GeminiCreditError(f"Key file {path} contains multiple entries; expected a single Gemini API key")
    val = entries[0]
    if "=" in val:
        lhs, _, rhs = val.partition("=")
        lhs_clean = lhs.strip()
        export_match = _EXPORT_PREFIX_RE.match(lhs_clean)
        var_name = export_match.group(1).strip() if export_match else lhs_clean
        if not _ENV_NAME_RE.match(var_name):
            raise GeminiCreditError(f"Key file {path} contains malformed or ambiguous assignment syntax")
        if var_name not in _ALLOWED_KEY_ENV_NAMES:
            raise GeminiCreditError(
                f"Key file {path} sets unrelated variable {redact(var_name)!r}; "
                "expected a bare key or a Gemini API key variable"
            )
        rhs_clean = rhs.strip()
        if not rhs_clean:
            raise GeminiCreditError(f"Key file {path} does not hold a plausible API key")
        if rhs_clean[0] in ("'", '"') or rhs_clean[-1] in ("'", '"'):
            if len(rhs_clean) < 2 or rhs_clean[0] != rhs_clean[-1]:
                raise GeminiCreditError(f"Key file {path} has malformed or ambiguous quoting")
            quote = rhs_clean[0]
            val = rhs_clean[1:-1]
            if quote in val:
                raise GeminiCreditError(f"Key file {path} has malformed or ambiguous quoting")
        else:
            val = rhs_clean
    elif val[0] in ("'", '"') or val[-1] in ("'", '"'):
        raise GeminiCreditError(f"Key file {path} has malformed or ambiguous quoting")
    if not _KEY_VALUE_RE.match(val):
        raise GeminiCreditError(f"Key file {path} does not hold a plausible API key")
    return val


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


def credit_opencode_config(
    models: Iterable[str] = (),
    *,
    key_file: Path | str,
    default_model: str = DEFAULT_CREDIT_MODEL,
) -> dict[str, Any]:
    """Isolated OpenCode config for a credit key: one custom provider, key read from a 0600 file."""
    key_path = Path(key_file) if isinstance(key_file, (Path, str)) else None
    if key_path is None or not str(key_file).strip() or not key_path.is_absolute():
        raise GeminiCreditError("Isolated credit config requires an absolute key file path")
    key_file_str = str(key_path)
    if any(ch in key_file_str for ch in ("{", "}", "\n", "\r", "\x00")):
        raise GeminiCreditError("Isolated credit config key file path contains unsafe characters")
    names = list(dict.fromkeys([*CREDIT_MODELS, *models]))
    return {
        "$schema": "https://opencode.ai/config.json",
        "model": f"{CREDIT_PROVIDER_ID}/{default_model}",
        "enabled_providers": [CREDIT_PROVIDER_ID],
        "provider": {
            CREDIT_PROVIDER_ID: {
                "npm": "@ai-sdk/google",
                "name": CREDIT_PROVIDER_NAME,
                "options": {"apiKey": "{file:" + key_file_str + "}"},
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
        self._heartbeats: dict[int, int] = {}
        self._watch_meta: dict[int, dict[str, Any]] = {}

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
            self._owner._write_text(self.key_path(key_id), value)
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
        now: float | None = None,
    ) -> int:
        """Append ledger entries deduplicated by ``id``.

        ``replace_ids`` (or every id, with ``upsert``) overwrite an existing
        entry when the new one is further along, so a message whose token counts
        grow after the first scan is charged at its final cost. A charge never
        moves backward: a scan that read a message before it finished cannot
        overwrite the final charge another scan already saved. Future-dated
        entries are rejected atomically before modifying the ledger.
        """
        limit = self._clock() if now is None else now
        cleaned: list[dict[str, Any]] = []
        for raw in entries:
            if isinstance(raw, Mapping):
                raw_ts = _parse_iso(raw.get("at"))
                if raw_ts is not None and raw_ts > limit + _TS_EPSILON_S:
                    raise GeminiCreditError("Usage event timestamp cannot be in the future")
            entry = self._clean_entry(raw)
            if entry is not None:
                cleaned.append(entry)
        replace = set(replace_ids)
        changed = False
        with self._key_lock(key_id):
            doc = self.read_ledger(key_id)
            by_id: dict[str, int] = {}
            for idx, e in enumerate(doc["entries"]):
                if isinstance(e, dict) and isinstance(e.get("id"), str):
                    by_id[e["id"]] = idx
            added = 0
            for entry in cleaned:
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
            cutoff = limit - _LEDGER_KEEP_DAYS * 86400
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
        now = self._clock()
        at_ts = _parse_iso(at) if at else now
        if at_ts is None:
            raise GeminiCreditError(f"Invalid --at timestamp: {at!r}")
        if at_ts > now + _TS_EPSILON_S:
            raise GeminiCreditError(f"Usage event timestamp cannot be in the future: {at!r}")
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
            now=now,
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

    def mark(
        self,
        key_id: str,
        kind: str,
        *,
        at: float | None = None,
        message: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Apply evidence: ``ok``, ``depleted``, ``free-tier`` or ``invalid-key``."""
        reg = self.registry()
        key_id = self.resolve(key_id, reg)
        row = reg["keys"][key_id]
        limit = self._clock() if now is None else now
        when = limit if at is None else float(at)
        if not math.isfinite(when):
            raise GeminiCreditError("Invalid evidence timestamp")
        if when > limit + _TS_EPSILON_S:
            raise GeminiCreditError("Status evidence timestamp cannot be in the future")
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
        if ok_at is not None and ok_at > now + _TS_EPSILON_S:
            # Never let a tampered future-dated okAt mark a key usable or hide failures.
            ok_at = None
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
            for e in self.read_ledger(key_id)["entries"]:
                ts = _parse_iso(e.get("at")) if isinstance(e, dict) else None
                if ts is not None and ts > now + _TS_EPSILON_S:
                    return False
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
        self._assert_private_dir(self.root, f"Credit key {key_id} storage directory")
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
            _, key = self._verified_key_file(key_id, expected_fingerprint=reg["keys"][key_id].get("fingerprint"))
            state["lastProbeAt"] = _iso(now)
            self._write_json(self.state_path(key_id), state)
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
                # A live request can succeed after this probe started.
                if prior_ok > self._clock():
                    prior_ok = 0.0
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
                self.mark(key_id, kind, at=now, message=_error_message(text), now=now)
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
                now=now,
            )

    # -- harvest (shares the Ultra scanner) -----------------------------

    def harvest(self, key_id: str, *, now: float | None = None) -> dict[str, Any]:
        """Fold the key's isolated OpenCode history into its ledger and status evidence."""
        from ccswap.opencode_ultra import _price_tokens

        explicit_now = now is not None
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
        # Messages written by a live child while scanning can land up to scan completion time;
        # anything beyond that is future-dated and fails closed so spend cannot escape the cycle.
        event_ceiling = now if explicit_now else max(now, self._clock())
        entries = []
        for mid, msg in scan["messages"].items():
            if msg["ts_s"] > event_ceiling + _TS_EPSILON_S:
                raise GeminiCreditError(f"OpenCode history for credit key {key_id} contains a future-dated usage event")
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
        success_ts = scan.get("latest_success_ts")
        if success_ts is not None and success_ts > event_ceiling + _TS_EPSILON_S:
            raise GeminiCreditError(f"OpenCode history for credit key {key_id} contains a future-dated usage event")
        scan_errors = sorted(scan.get("errors") or (), reverse=True)
        for err_ts, _err_msg in scan_errors:
            if err_ts > event_ceiling + _TS_EPSILON_S:
                raise GeminiCreditError(f"OpenCode history for credit key {key_id} contains a future-dated usage event")
        # Upsert: a message scanned mid-stream is charged again once its final counts land.
        added = self.add_entries(key_id, entries, upsert=True, now=event_ceiling) if entries else 0
        # Spend from every message counts, but only this enrollment's turns say anything
        # about whether the current credential works.
        epoch = _parse_iso(row.get("enrolledAt"))
        if success_ts is not None and (success_ts < start or (epoch is not None and success_ts < epoch)):
            success_ts = None
        if success_ts is not None:
            # mark compares with the saved okAt under the key lock, so an older scan cannot
            # move okAt backward past a newer success and revive a cleared failure.
            self.mark(key_id, "ok", at=success_ts, now=event_ceiling)
        # Look at every error after the last success, newest first, and act on the
        # newest one that says something about the key. A timeout after a 402
        # must not hide the 402.
        markers = {"depleted": "depletedAt", "free-tier": "freeTierAt", "invalid-key": "invalidKeyAt"}
        for err_ts, err_msg in scan_errors:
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
                self.mark(key_id, kind, at=err_ts, message=err_msg, now=event_ceiling)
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
        explicit_now = now is not None
        now = self._clock() if now is None else now
        reg = self.registry()
        row = reg["keys"][key_id]
        ledger_error = None
        harvest_error = None
        if harvest:
            try:
                self.harvest(key_id, now=now if explicit_now else None)
            except Exception as exc:  # noqa: BLE001 - uncounted spend fails closed below
                harvest_error = redact(str(exc))[:300] or type(exc).__name__
        check_now = now if explicit_now else max(now, self._clock())
        try:
            ledger_doc = self.read_ledger(key_id)
            for e in ledger_doc["entries"]:
                ts = _parse_iso(e.get("at")) if isinstance(e, dict) else None
                if ts is not None and ts > check_now + _TS_EPSILON_S:
                    raise GeminiCreditError(f"Spend ledger for credit key {key_id} contains a future-dated usage event")
            spend = self.cycle_spend(key_id, row, check_now)
        except Exception as exc:  # noqa: BLE001 - a broken ledger fails closed
            ledger_error = str(exc)
            start, nxt = billing_cycle(check_now, int(row.get("resetDay") or DEFAULT_RESET_DAY))
            spend = {"cycleStart": _iso(start), "resetsAt": _iso(nxt), "spentUsd": None, "entries": 0}
        ceiling = _row_usd(row, "ceilingUsd", DEFAULT_CEILING_USD)
        state = self.read_state(key_id)
        spent = spend["spentUsd"]
        if spent is None:
            status, detail = STATUS_SPEND_UNKNOWN, ledger_error or "ledger unreadable"
            spent_val = ceiling
        elif harvest_error is not None:
            # New spend could not be counted, so the ledger total cannot be trusted.
            status, detail = STATUS_SPEND_UNKNOWN, f"spend could not be harvested: {harvest_error}"
            spent_val = spent
        else:
            status, detail = self._status_from(state, spent, ceiling, check_now)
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
        if not self.registry_file.exists() and not self.registry_file.is_symlink():
            return None, []
        reasons: list[str] = []
        reg = self.registry()
        for key_id in self.ordered_ids(reg):
            if reg["keys"][key_id].get("disabled"):
                reasons.append(f"credit key {key_id} is disabled")
                continue
            row = self.key_status(key_id)
            if probe and row["status"] in PROBE_RECOVERABLE_STATUSES and self.probe_due(key_id):
                try:
                    self.probe(key_id)
                except _CandidateKeyFileError as exc:
                    reasons.append(f"credit key {key_id} cannot be probed: {redact(str(exc))}")
                    continue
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

    @staticmethod
    def _assert_private_dir(path: Path, label: str) -> None:
        try:
            st = os.lstat(path)
        except OSError:
            raise GeminiCreditError(f"{label} is missing or unreadable") from None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise GeminiCreditError(f"{label} is unsafe")
        if stat.S_IMODE(st.st_mode) != 0o700:
            raise GeminiCreditError(f"{label} must have mode 0o700")
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            raise GeminiCreditError(f"{label} has unexpected owner")

    @staticmethod
    def _assert_private_file(path: Path, label: str) -> None:
        try:
            st = os.lstat(path)
        except OSError:
            raise GeminiCreditError(f"{label} is missing or unreadable") from None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise GeminiCreditError(f"{label} is unsafe")
        if stat.S_IMODE(st.st_mode) != 0o600:
            raise GeminiCreditError(f"{label} must have mode 0o600")
        if st.st_nlink != 1:
            raise GeminiCreditError(f"{label} must not be hard-linked")
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            raise GeminiCreditError(f"{label} has unexpected owner")

    def _verified_key_file(self, key_id: str, *, expected_fingerprint: str | None = None) -> tuple[Path, str]:
        # Global custody directory invariants: failure affects the whole pool and must not be isolated per key.
        self._assert_private_dir(self.root, f"Credit key {key_id} storage directory")
        self._assert_private_dir(self.keys_dir, f"Credit key {key_id} custody directory")
        keys_dir_resolved = self.keys_dir.resolve()
        if any(ch in str(keys_dir_resolved) for ch in ("{", "}", "\n", "\r", "\x00")):
            raise GeminiCreditError(f"Credit key {key_id} custody directory path contains unsafe characters")
        path = self.key_path(key_id)
        try:
            self._assert_private_file(path, f"Credit key {key_id} custody file")
            resolved = path.resolve()
            if resolved.parent != keys_dir_resolved:
                raise GeminiCreditError(f"Credit key {key_id} custody file resolves outside custody")
            if any(ch in str(resolved) for ch in ("{", "}", "\n", "\r", "\x00")):
                raise GeminiCreditError(f"Credit key {key_id} custody file path contains unsafe characters")
            secret = read_key_file(resolved)
            if expected_fingerprint is not None and key_fingerprint(secret) != expected_fingerprint:
                raise GeminiCreditError(f"Credit key {key_id} custody file does not match registry")
        except GeminiCreditError as exc:
            raise _CandidateKeyFileError(str(exc)) from None
        return resolved, secret

    def _verify_xdg_tree(self, key_id: str, xdg_root: Path) -> None:
        self._assert_private_dir(self.root, f"Credit key {key_id} storage directory")
        self._assert_private_dir(self.root / "xdg", f"Credit key {key_id} XDG root")
        self._assert_private_dir(xdg_root, f"Credit key {key_id} isolated XDG directory")
        if xdg_root.resolve() != self.xdg_dir(key_id).resolve():
            raise GeminiCreditError(f"Credit key {key_id} XDG directory does not match isolated custody path")
        for rel in ("data", "data/opencode", "config", "config/opencode", "cache", "state"):
            self._assert_private_dir(xdg_root / rel, f"Credit key {key_id} XDG subdirectory")

    def _verify_credit_config(self, key_id: str, cfg_path: Path, key_file: Path, secret: str) -> None:
        from ccswap.opencode_ultra import _FORBIDDEN_CONFIG_TOKENS

        self._assert_private_file(cfg_path, f"Credit key {key_id} opencode.json")
        try:
            body = cfg_path.read_text(encoding="utf-8")
            doc = json.loads(body)
        except (OSError, ValueError, UnicodeError):
            raise GeminiCreditError(f"Credit key {key_id} opencode.json is unreadable or invalid") from None
        if not isinstance(doc, dict):
            raise GeminiCreditError(f"Credit key {key_id} opencode.json is invalid")
        if secret in body or _GOOGLE_KEY_SHAPE_RE.search(body):
            raise GeminiCreditError(f"Credit key {key_id} opencode.json must not contain raw key material")
        lowered = body.lower()
        for forbidden in _FORBIDDEN_CONFIG_TOKENS:
            if forbidden in lowered:
                raise GeminiCreditError(f"Credit key {key_id} opencode.json contains forbidden configuration")
        if "{env:" in body:
            raise GeminiCreditError(f"Credit key {key_id} opencode.json must not reference environment secrets")
        if doc.get("enabled_providers") != [CREDIT_PROVIDER_ID]:
            raise GeminiCreditError(f"Credit key {key_id} opencode.json enables unexpected providers")
        providers = doc.get("provider")
        if not isinstance(providers, dict) or set(providers) != {CREDIT_PROVIDER_ID}:
            raise GeminiCreditError(f"Credit key {key_id} opencode.json defines unexpected providers")
        provider = providers.get(CREDIT_PROVIDER_ID)
        options = provider.get("options") if isinstance(provider, dict) else None
        expected_ref = "{file:" + str(key_file) + "}"
        if not isinstance(options, dict) or options.get("apiKey") != expected_ref:
            raise GeminiCreditError(f"Credit key {key_id} opencode.json apiKey isolation check failed")

    def prepare_xdg(self, key_id: str, models: Iterable[str]) -> Path:
        reg = self.registry()
        row = reg["keys"].get(key_id)
        if row is None:
            raise GeminiCreditError(f"Credit key {key_id} is not enrolled")
        key_file, secret = self._verified_key_file(key_id, expected_fingerprint=row.get("fingerprint"))
        root = self.xdg_dir(key_id)
        for d in (
            self.root,
            self.root / "xdg",
            root,
            root / "data",
            root / "data" / "opencode",
            root / "config",
            root / "config" / "opencode",
            root / "cache",
            root / "state",
        ):
            self._owner._ensure_private_dir(d)
        self._verify_xdg_tree(key_id, root)
        cfg_path = root / "config" / "opencode" / "opencode.json"
        self._write_json(cfg_path, credit_opencode_config(models, key_file=key_file))
        self._verify_credit_config(key_id, cfg_path, key_file, secret)
        return root

    def build_env(self, key_id: str, xdg_root: Path, base_env: Mapping[str, str] | None = None) -> dict[str, str]:
        from ccswap.opencode_ultra import ISOLATED_OPENCODE_FLAGS, build_isolated_env

        reg = self.registry()
        row = reg["keys"].get(key_id)
        if row is None:
            raise GeminiCreditError(f"Credit key {key_id} is not enrolled")
        key_file, secret = self._verified_key_file(key_id, expected_fingerprint=row.get("fingerprint"))
        self._verify_xdg_tree(key_id, xdg_root)
        self._verify_credit_config(key_id, xdg_root / "config" / "opencode" / "opencode.json", key_file, secret)

        # Strict allowlist: never forward unrelated API keys, tokens, secrets,
        # dynamic loader hooks, or config overrides into the child process.
        source_env = os.environ if base_env is None else base_env
        filtered_base: dict[str, str] = {}
        for name, val in source_env.items():
            if not isinstance(name, str) or not isinstance(val, str):
                continue
            if name not in _SAFE_CHILD_ENV_EXACT and not _LC_ENV_RE.match(name):
                continue
            if name in _PROXY_ENV_NAMES and "@" in val:
                continue
            filtered_base[name] = val

        # Inherited inline config could add providers or override the credit-only config.
        env = build_isolated_env(xdg_root, filtered_base, strip_all_config_content=True)

        # Fail closed if any isolation invariant does not hold.
        for forbidden in _FORBIDDEN_CHILD_ENV_NAMES:
            if forbidden in env:
                raise GeminiCreditError(f"Refusing to launch: forbidden env var {forbidden} present in child env")
        expected_isolation = {
            "XDG_DATA_HOME": str(xdg_root / "data"),
            "XDG_CONFIG_HOME": str(xdg_root / "config"),
            "XDG_CACHE_HOME": str(xdg_root / "cache"),
            "XDG_STATE_HOME": str(xdg_root / "state"),
            "OPENCODE_CONFIG_DIR": str(xdg_root / "config" / "opencode"),
            **ISOLATED_OPENCODE_FLAGS,
        }
        for name, expected in expected_isolation.items():
            if env.get(name) != expected:
                raise GeminiCreditError(f"Refusing to launch: child env isolation variable {name} is not set")

        known_secrets = {secret}
        for other_id in reg["keys"]:
            if other_id != key_id:
                with contextlib.suppress(ClaudeSwitchError, OSError):
                    known_secrets.add(self.key_value(other_id))
        for val in env.values():
            if any(s and s in val for s in known_secrets) or _GOOGLE_KEY_SHAPE_RE.search(val):
                raise GeminiCreditError("Refusing to launch: sensitive key material detected in child environment")
        return env

    def run(self, key_id: str, opencode_bin: str, opencode_args: list[str], *, quiet: bool = False) -> int:
        """Run OpenCode on a credit key under a spend watchdog; returns the exit code.

        Unlike the Ultra path this does not ``exec``: ccswap stays as the parent
        so it can stop the session when the key reaches its ceiling or Google
        answers 402. The child runs inside a dedicated process group behind a
        heartbeat-monitored guardian so stopping, suspending, or killing the
        supervisor cannot leave billable jobs running.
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
            # Take the live lock and recheck the key under the registry lock before preparing the
            # isolated config/env, so a concurrent `keys remove` either finishes first (and we
            # refuse) or sees the live session and refuses itself.
            with self._lock():
                fcntl.flock(fd, fcntl.LOCK_SH)
                row = self.registry()["keys"].get(key_id)
                if row is None:
                    raise GeminiCreditError(f"Credit key {key_id} is no longer enrolled")
                if row.get("disabled"):
                    raise GeminiCreditError(f"Credit key {key_id} is disabled")
                # Recheck usability here: the caller's check ran before this lock, so the key
                # may have been rotated (a replacement starts as unknown) or used up since.
                # Under the registry lock the status, the custody file and the isolated config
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
            saved_tty_fg: int | None = None
            saved_termios: Any = None
            if os.isatty(0):
                with contextlib.suppress(OSError):
                    fg = os.tcgetpgrp(0)
                    if fg == os.getpgrp():
                        saved_tty_fg = fg
                        if termios is not None:
                            with contextlib.suppress(OSError, termios.error):
                                saved_termios = termios.tcgetattr(0)
            read_fd: int | None = None
            write_fd: int | None = None
            meta_read_fd: int | None = None
            meta_write_fd: int | None = None
            try:
                read_fd, write_fd = os.pipe()
                meta_read_fd, meta_write_fd = os.pipe()
            except OSError as exc:
                for pipe_fd in (read_fd, write_fd, meta_read_fd, meta_write_fd):
                    if pipe_fd is not None:
                        with contextlib.suppress(OSError):
                            os.close(pipe_fd)
                raise GeminiCreditError(f"Cannot establish supervisor channel: {exc.strerror or type(exc).__name__}") from None
            child = None
            try:
                os.set_inheritable(write_fd, False)
                os.set_blocking(write_fd, False)
                os.set_inheritable(meta_read_fd, False)
                os.set_blocking(meta_read_fd, False)
                os.set_inheritable(fd, False)
                heartbeat_interval = max(0.02, min(float(WATCH_INTERVAL_S), float(WATCH_HEARTBEAT_S)))
                heartbeat_timeout = max(float(WATCH_HEARTBEAT_TIMEOUT_S), heartbeat_interval * 3.0)
                guardian_grace = max(0.05, min(float(WATCH_KILL_GRACE_S), float(WATCH_KILL_GRACE_S) * 0.7))
                guardian_cmd = [
                    sys.executable,
                    "-I",
                    "-c",
                    _CHILD_GUARDIAN_CODE,
                    f"--meta-fd={meta_write_fd}",
                    f"--lock-fd={fd}",
                    str(read_fd),
                    f"{heartbeat_timeout:.3f}",
                    f"{guardian_grace:.3f}",
                    opencode_bin,
                    *args,
                ]
                try:
                    child = subprocess.Popen(
                        guardian_cmd,
                        env=env,
                        close_fds=True,
                        pass_fds=(read_fd, meta_write_fd, fd),
                        process_group=0,
                    )
                finally:
                    with contextlib.suppress(OSError):
                        os.close(read_fd)
                    with contextlib.suppress(OSError):
                        os.close(meta_write_fd)
                del env
                guardian_pid = getattr(child, "pid", None)
                guardian_pgid = (
                    guardian_pid
                    if isinstance(guardian_pid, int) and guardian_pid > 0 and guardian_pid != os.getpgrp()
                    else None
                )
                self._heartbeats[id(child)] = write_fd
                self._watch_meta[id(child)] = {
                    "guardian_pgid": guardian_pgid,
                    "meta_fd": meta_read_fd,
                    "meta_buf": b"",
                    "owned_pgid": None,
                    "saved_tty_fg": saved_tty_fg,
                    "saved_termios": saved_termios,
                    "status_timed_out": False,
                }
                return self._watch(key_id, child)
            finally:
                hb_fd = self._heartbeats.pop(id(child), None) if child is not None else write_fd
                if hb_fd is not None:
                    with contextlib.suppress(OSError):
                        os.close(hb_fd)
                if child is not None:
                    meta_ref = self._watch_meta.get(id(child))
                    pgid = (meta_ref.get("guardian_pgid") if meta_ref else None) or self._isolated_pgid(child)
                    guardian_exited = hasattr(child, "poll") and child.poll() is not None
                    owned_pgid = self._poll_owned_pgid(child, wait_eof=guardian_exited)
                    if (
                        (hasattr(child, "poll") and child.poll() is None)
                        or self._pgid_alive(pgid)
                        or self._pgid_alive(owned_pgid)
                    ):
                        self._stop(child, pgid=pgid, owned_pgid=owned_pgid)
                        owned_pgid = self._poll_owned_pgid(child, wait_eof=True)
                        if self._pgid_alive(owned_pgid):
                            self._stop_pgid(owned_pgid)
                    self._restore_terminal(child, pgid=pgid, owned_pgid=owned_pgid)
                    meta = self._watch_meta.pop(id(child), None)
                    if meta is not None and meta.get("meta_fd") is not None:
                        with contextlib.suppress(OSError):
                            os.close(meta["meta_fd"])
                elif meta_read_fd is not None:
                    with contextlib.suppress(OSError):
                        os.close(meta_read_fd)
        finally:
            # Close without flock(LOCK_UN): the guardian inherits this open file
            # description so the shared lock stays held through guardian cleanup if
            # the supervisor dies abruptly; closing the last descriptor releases it.
            with contextlib.suppress(OSError):
                os.close(fd)

    @staticmethod
    def _isolated_pgid(child: subprocess.Popen) -> int | None:
        pid = getattr(child, "pid", None)
        if not isinstance(pid, int) or pid <= 0:
            return None
        try:
            pgid = os.getpgid(pid)
        except OSError:
            return None
        if pgid == pid and pgid != os.getpgrp():
            return pgid
        return None

    @staticmethod
    def _pgid_alive(pgid: int | None) -> bool:
        if pgid is None or pgid <= 0 or pgid == os.getpgrp():
            return False
        try:
            os.killpg(pgid, 0)
            return True
        except ProcessLookupError:
            return False
        except OSError:
            return False

    @staticmethod
    def _signal_target(child: subprocess.Popen, sig: int, *, pgid: int | None = None) -> None:
        if pgid is not None and pgid > 0 and pgid != os.getpgrp():
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(pgid, sig)
            return
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            child.send_signal(sig)

    @classmethod
    def _stop_pgid(
        cls,
        pgid: int | None,
        *,
        sig: int = signal.SIGTERM,
        grace_s: float | None = None,
    ) -> None:
        if not cls._pgid_alive(pgid):
            return
        assert pgid is not None
        target_sig = signal.SIGTERM if sig == getattr(signal, "SIGTSTP", None) else sig
        if target_sig != signal.SIGKILL:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(pgid, target_sig)
            if hasattr(signal, "SIGCONT"):
                with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                    os.killpg(pgid, signal.SIGCONT)
            wait_grace = max(0.05, float(WATCH_KILL_GRACE_S if grace_s is None else grace_s))
            deadline = time.monotonic() + wait_grace
            while cls._pgid_alive(pgid) and time.monotonic() < deadline:
                time.sleep(0.02)
        if cls._pgid_alive(pgid):
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(pgid, signal.SIGKILL)
            kill_deadline = time.monotonic() + 2.0
            while cls._pgid_alive(pgid) and time.monotonic() < kill_deadline:
                time.sleep(0.02)
                if cls._pgid_alive(pgid):
                    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                        os.killpg(pgid, signal.SIGKILL)

    def _poll_owned_pgid(self, child: subprocess.Popen, *, wait_eof: bool = False) -> int | None:
        meta = self._watch_meta.get(id(child))
        if meta is None:
            return None
        mfd = meta.get("meta_fd")
        if mfd is not None:
            deadline = time.monotonic() + 1.0 if wait_eof else 0.0
            while True:
                try:
                    chunk = os.read(mfd, 4096)
                except BlockingIOError:
                    if not wait_eof or time.monotonic() >= deadline:
                        break
                    try:
                        ready, _, _ = select.select([mfd], [], [], min(0.05, max(0.0, deadline - time.monotonic())))
                    except (InterruptedError, OSError):
                        break
                    if not ready:
                        continue
                    continue
                except OSError:
                    chunk = b""
                if not chunk:
                    with contextlib.suppress(OSError):
                        os.close(mfd)
                    meta["meta_fd"] = None
                    break
                meta["meta_buf"] += chunk
            lines = meta["meta_buf"].splitlines()
            if b"failed" in lines:
                meta["owned_pgid"] = None
            elif meta["owned_pgid"] is None:
                for line in lines:
                    if line.startswith(b"pgid:"):
                        try:
                            pgid = int(line[5:].strip())
                        except ValueError:
                            continue
                        if pgid > 0 and pgid != os.getpgrp():
                            meta["owned_pgid"] = pgid
                            break
        return meta.get("owned_pgid")

    def _restore_terminal(
        self,
        child: subprocess.Popen,
        *,
        pgid: int | None = None,
        owned_pgid: int | None = None,
        force_termios: bool = False,
    ) -> None:
        meta = self._watch_meta.get(id(child))
        if meta is None or meta.get("saved_tty_fg") is None:
            return
        saved_fg = meta["saved_tty_fg"]
        saved_termios = meta.get("saved_termios")
        candidates = {p for p in (pgid, owned_pgid, meta.get("owned_pgid")) if p is not None and p > 0}
        if not candidates or not os.isatty(0):
            return
        prev_ttou = None
        changed_ttou = False
        try:
            if hasattr(signal, "SIGTTOU"):
                with contextlib.suppress(ValueError, OSError):
                    prev_ttou = signal.signal(signal.SIGTTOU, signal.SIG_IGN)
                    changed_ttou = True
            with contextlib.suppress(OSError):
                current_fg = os.tcgetpgrp(0)
                if current_fg in candidates:
                    os.tcsetpgrp(0, saved_fg)
                    if saved_termios is not None and termios is not None:
                        with contextlib.suppress(OSError, termios.error):
                            termios.tcsetattr(0, termios.TCSANOW, saved_termios)
                elif force_termios and current_fg == saved_fg and saved_termios is not None and termios is not None:
                    with contextlib.suppress(OSError, termios.error):
                        termios.tcsetattr(0, termios.TCSANOW, saved_termios)
        finally:
            if changed_ttou and hasattr(signal, "SIGTTOU"):
                with contextlib.suppress(ValueError, OSError, TypeError):
                    signal.signal(signal.SIGTTOU, prev_ttou)

    def _close_heartbeat(self, child: subprocess.Popen) -> None:
        hb_fd = self._heartbeats.pop(id(child), None)
        if hb_fd is not None:
            with contextlib.suppress(OSError):
                os.close(hb_fd)

    def _pulse_heartbeat(self, child: subprocess.Popen) -> None:
        hb_fd = self._heartbeats.get(id(child))
        if hb_fd is not None:
            with contextlib.suppress(BlockingIOError, BrokenPipeError, OSError):
                os.write(hb_fd, b".")

    def _watch(self, key_id: str, child: subprocess.Popen) -> int:
        meta_ref = self._watch_meta.get(id(child))
        pgid = (meta_ref.get("guardian_pgid") if meta_ref else None) or self._isolated_pgid(child)
        stopping = {"active": False}
        created_meta = meta_ref is None
        if created_meta:
            self._watch_meta[id(child)] = {
                "guardian_pgid": pgid,
                "meta_fd": None,
                "meta_buf": b"",
                "owned_pgid": None,
                "saved_tty_fg": None,
                "saved_termios": None,
                "status_timed_out": False,
            }
        self._poll_owned_pgid(child)
        guardian_rc: int | None = None

        def _forward(signum, _frame):
            if stopping["active"]:
                self._signal_target(child, signal.SIGKILL, pgid=pgid)
                owned = self._poll_owned_pgid(child)
                if self._pgid_alive(owned):
                    assert owned is not None
                    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                        os.killpg(owned, signal.SIGKILL)
                return
            stopping["active"] = True
            self._close_heartbeat(child)
            target_sig = signal.SIGTERM if signum == getattr(signal, "SIGTSTP", None) else signum
            self._signal_target(child, target_sig, pgid=pgid)
            if hasattr(signal, "SIGCONT"):
                self._signal_target(child, signal.SIGCONT, pgid=pgid)
            raise _SupervisorStop(signum)

        previous = {}
        handled_signals = [
            s
            for s in (
                signal.SIGTERM,
                signal.SIGINT,
                signal.SIGHUP,
                getattr(signal, "SIGQUIT", None),
                getattr(signal, "SIGTSTP", None),
            )
            if s is not None
        ]
        for sig in handled_signals:
            with contextlib.suppress(ValueError, OSError):
                previous[sig] = signal.signal(sig, _forward)
        try:
            rc = self._watch_loop(key_id, child, pgid=pgid)
            guardian_rc = rc
            return rc if rc >= 0 else 128 + (-rc)
        except _SupervisorStop as stop:
            stopping["active"] = True
            self._close_heartbeat(child)
            owned_pgid = self._poll_owned_pgid(child)
            self._stop(child, pgid=pgid, owned_pgid=owned_pgid, sig=stop.signum)
            owned_pgid = self._poll_owned_pgid(child, wait_eof=True)
            if self._pgid_alive(owned_pgid):
                self._stop_pgid(owned_pgid, sig=stop.signum)
            return 128 + stop.signum
        finally:
            stopping["active"] = True
            self._close_heartbeat(child)
            guardian_exited = hasattr(child, "poll") and child.poll() is not None
            owned_pgid = self._poll_owned_pgid(child, wait_eof=guardian_exited)
            if (
                (hasattr(child, "poll") and child.poll() is None)
                or self._pgid_alive(pgid)
                or self._pgid_alive(owned_pgid)
            ):
                self._stop(child, pgid=pgid, owned_pgid=owned_pgid)
                owned_pgid = self._poll_owned_pgid(child, wait_eof=True)
                if self._pgid_alive(owned_pgid):
                    self._stop_pgid(owned_pgid)
            self._restore_terminal(
                child,
                pgid=pgid,
                owned_pgid=owned_pgid,
                force_termios=(guardian_rc is not None and guardian_rc < 0),
            )
            for sig, handler in previous.items():
                with contextlib.suppress(ValueError, OSError, TypeError):
                    signal.signal(sig, handler)
            meta = self._watch_meta.get(id(child))
            status_timed_out = bool(meta and meta.get("status_timed_out"))
            if created_meta:
                self._watch_meta.pop(id(child), None)
            if not status_timed_out and hasattr(child, "poll") and child.poll() is not None:
                # Fold in what the session spent since the last check (or all of it, for a
                # run shorter than one interval) while the live lock is still held.
                with contextlib.suppress(Exception):
                    self.harvest(key_id)

    def _watch_loop(self, key_id: str, child: subprocess.Popen, *, pgid: int | None = None) -> int:
        status_failures = 0
        beat_interval = max(0.02, min(float(WATCH_INTERVAL_S), float(WATCH_HEARTBEAT_S)))
        self._pulse_heartbeat(child)
        last_beat = time.monotonic()
        while True:
            check_at = time.monotonic() + float(WATCH_INTERVAL_S)
            while True:
                now = time.monotonic()
                remaining = check_at - now
                if remaining <= 0:
                    break
                until_beat = max(0.02, beat_interval - (now - last_beat))
                step = min(remaining, until_beat)
                try:
                    return child.wait(timeout=step)
                except subprocess.TimeoutExpired:
                    self._poll_owned_pgid(child)
                    now = time.monotonic()
                    if now - last_beat >= beat_interval:
                        self._pulse_heartbeat(child)
                        last_beat = now

            # Run the status/ledger check off the main thread so slow lock or DB
            # waits do not starve guardian heartbeats, while enforcing a bounded
            # timeout so hung checks fail closed (and supervisor SIGSTOP freezes
            # the main thread so heartbeats stop).
            done = threading.Event()
            outcome: dict[str, Any] = {}

            def _check_status() -> None:
                try:
                    outcome["row"] = self.key_status(key_id)
                except Exception as exc:  # noqa: BLE001 - handled on main thread
                    outcome["error"] = exc
                finally:
                    done.set()

            worker = threading.Thread(target=_check_status, name="ccswap-credit-status", daemon=True)
            worker.start()
            status_timeout = max(0.05, float(WATCH_STATUS_TIMEOUT_S))
            status_deadline = time.monotonic() + status_timeout
            last_tick = time.monotonic()
            while not done.is_set():
                if hasattr(child, "poll"):
                    rc = child.poll()
                    if rc is not None:
                        return rc
                self._poll_owned_pgid(child)
                now = time.monotonic()
                if now - last_tick > 1.0:
                    # We were stopped (Ctrl+Z, then fg); the pause is not the check's fault.
                    status_deadline += now - last_tick
                last_tick = now
                if now >= status_deadline:
                    meta = self._watch_meta.get(id(child))
                    if meta is not None:
                        meta["status_timed_out"] = True
                    print(
                        f"ccswap opencode-ultra run: stopping, status check for credit key {key_id} timed out",
                        file=sys.stderr,
                    )
                    self._close_heartbeat(child)
                    self._stop(child, pgid=pgid, owned_pgid=self._poll_owned_pgid(child))
                    return 3
                if now - last_beat >= beat_interval:
                    self._pulse_heartbeat(child)
                    last_beat = now
                wait_s = min(
                    0.05,
                    max(0.0, status_deadline - now),
                    max(0.0, beat_interval - (now - last_beat)),
                )
                done.wait(timeout=wait_s)

            if hasattr(child, "poll"):
                rc = child.poll()
                if rc is not None:
                    return rc
            now = time.monotonic()
            if now - last_beat >= beat_interval:
                self._pulse_heartbeat(child)
                last_beat = now

            if "error" in outcome:
                status_failures += 1
                if status_failures >= WATCH_MAX_STATUS_FAILURES:
                    print(
                        f"ccswap opencode-ultra run: stopping, cannot read the status of credit key {key_id}",
                        file=sys.stderr,
                    )
                    self._close_heartbeat(child)
                    self._stop(child, pgid=pgid, owned_pgid=self._poll_owned_pgid(child))
                    return 3
                continue
            status_failures = 0
            row = outcome["row"]
            if row["disabled"] or row["status"] != STATUS_OK:
                reason = "disabled" if row["disabled"] else row["status"]
                print(
                    f"ccswap opencode-ultra run: stopping, credit key {key_id} is {reason}"
                    f" (spent ${row['spentUsd'] or 0:.2f} of ${row['ceilingUsd']:.2f} ceiling)",
                    file=sys.stderr,
                )
                self._close_heartbeat(child)
                self._stop(child, pgid=pgid, owned_pgid=self._poll_owned_pgid(child))
                return 3

    @classmethod
    def _stop(
        cls,
        child: subprocess.Popen,
        *,
        pgid: int | None = None,
        owned_pgid: int | None = None,
        sig: int = signal.SIGTERM,
    ) -> None:
        if pgid is None:
            pgid = cls._isolated_pgid(child)
        target_sig = signal.SIGTERM if sig == getattr(signal, "SIGTSTP", None) else sig
        guardian_timed_out = False
        if hasattr(child, "poll") and child.poll() is None:
            cls._signal_target(child, target_sig, pgid=pgid)
            if target_sig != signal.SIGKILL and hasattr(signal, "SIGCONT"):
                cls._signal_target(child, signal.SIGCONT, pgid=pgid)
            try:
                child.wait(timeout=WATCH_KILL_GRACE_S)
            except subprocess.TimeoutExpired:
                guardian_timed_out = True
                cls._signal_target(child, signal.SIGKILL, pgid=pgid)
                with contextlib.suppress(OSError):
                    child.wait()
        cls._stop_pgid(pgid, sig=signal.SIGKILL)
        cls._stop_pgid(owned_pgid, sig=signal.SIGKILL if guardian_timed_out else target_sig)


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
