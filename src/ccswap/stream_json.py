"""Structured Claude Code ``stream-json`` responses for fail-closed quota refusals.

When an SDK host such as T3 Code spawns ``ccswap run --auto-pick --fail-closed``
with Claude Code's bidirectional ``--output-format stream-json --input-format
stream-json`` protocol, exiting 3 with plain stderr looks like a generic
subprocess crash before the turn started. Responding in Claude Code's own
``stream-json`` protocol instead lets the host:

- receive a 100% ``get_usage`` window with the earliest reset time during usage
  probes (so new-thread and active-thread fallback routing can fire); and
- receive a native rejected ``rate_limit_event`` plus 429 error ``result`` on a
  user turn (so the host classifies the failure as a usage limit with the real
  reset time rather than a transport crash).

Only quota-blocked refusals use this path: if no enabled account is blocked by
quota (for example, every account only needs re-login), ``ccswap run`` still
exits 3 on stderr so an authentication outage is never mislabeled as a rate
limit.
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import IO, TYPE_CHECKING

from ccswap import oauth
from ccswap.json_output import (
    USAGE_NO_CREDENTIALS,
    USAGE_RELOGIN_REQUIRED,
    USAGE_TOKEN_EXPIRED,
)
from ccswap.poll_policy import parse_reset_ts
from ccswap.session import SessionManager, _unexpired_usage_floor
from ccswap.settings import (
    GateThresholds,
    effective_model_names,
    gate_thresholds,
    load_guard_settings,
    load_settings,
    parse_window_selection,
)

if TYPE_CHECKING:
    from ccswap.switcher import ClaudeAccountSwitcher


@dataclass(frozen=True)
class FailClosedQuotaSummary:
    """Earliest quota-block window across enabled accounts for stream-json reporting."""

    rate_limit_type: str  # "five_hour" | "seven_day"
    resets_at_iso: str | None
    resets_at_epoch: int | None
    message: str


def _flag_value(args: Sequence[str], flag: str) -> str | None:
    prefix = f"{flag}="
    for idx, arg in enumerate(args):
        if arg == flag and idx + 1 < len(args):
            return args[idx + 1]
        if arg.startswith(prefix):
            return arg[len(prefix) :]
    return None


def is_claude_stream_json_invocation(args: Sequence[str]) -> bool:
    """True when forwarded Claude args request the bidirectional stream-json SDK protocol."""
    return (
        _flag_value(args, "--output-format") == "stream-json"
        and _flag_value(args, "--input-format") == "stream-json"
    )


def resumed_session_id(args: Sequence[str]) -> str | None:
    """Return the ``--resume`` session ID from forwarded Claude args, if present."""
    value = _flag_value(args, "--resume") or _flag_value(args, "-r")
    return value.strip() if value and value.strip() else None


def fail_closed_quota_summary(
    switcher: ClaudeAccountSwitcher,
    *,
    require_session: bool = False,
) -> FailClosedQuotaSummary | None:
    """Build a quota-exhaustion summary from cached usage when at least one account is quota-blocked.

    Returns ``None`` when no enabled non-API-key account has a blocking quota
    window (for example, when every account needs re-login or has no readable
    usage), so callers fall back to plain exit code 3.
    """
    seq = switcher._get_sequence_data_migrated() or {}
    order = [str(num) for num in seq.get("sequence", [])]
    if not order:
        return None
    accounts = seq.get("accounts") if isinstance(seq.get("accounts"), dict) else {}
    settings = load_settings(switcher.backup_dir)
    current = SessionManager._default_login_identity()
    active = switcher._find_account_slot(seq, *current) if current else None
    entries = switcher.usage_entries_by_account(fetch=set())
    gates = gate_thresholds(settings)
    hard_ceiling = load_guard_settings(switcher.backup_dir).block_threshold
    ceiling_gates = GateThresholds(
        hard_ceiling,
        {k: min(v, hard_ceiling) for k, v in gates.overrides.items() if v < gates.default},
    )
    models = effective_model_names(settings)
    account_windows = parse_window_selection(settings.windows)

    # (reset_ts_or_inf, rate_limit_type, resets_at_iso, resets_at_epoch)
    quota_hits: list[tuple[float, str, str | None, int | None]] = []
    details: list[str] = []

    for n in order:
        if switcher._disabled_from_data(seq, n) or switcher.account_kind_for(n) == "api_key":
            continue
        record = accounts.get(n) if isinstance(accounts.get(n), dict) else {}
        email = record.get("email") or ""
        who = f"Account-{n} ({email})" if email else f"Account-{n}"
        if require_session and n == active:
            details.append(f"{who}: active login skipped (--require-session)")
            continue
        entry = entries.get(n)
        sentinel = getattr(entry, "sentinel", None) if entry is not None else None
        dv = entry.decision_value() if entry is not None else None
        if sentinel in (USAGE_RELOGIN_REQUIRED, USAGE_NO_CREDENTIALS):
            fix = (
                "run '/login', then 'ccswap add'"
                if n == active
                else f"run 'ccswap relogin {n}'"
            )
            details.append(f"{who}: {sentinel} ({fix})")
            continue
        if isinstance(dv, str) and dv != USAGE_TOKEN_EXPIRED:
            details.append(f"{who}: {dv}")
            continue
        usage_dict = dv if isinstance(dv, dict) else None
        if usage_dict is None and entry is not None and isinstance(getattr(entry, "last_good", None), dict):
            usage_dict = _unexpired_usage_floor(entry.last_good) or None
        windows = (
            oauth.relevant_windows(usage_dict, models, account_windows)
            if usage_dict
            else []
        )
        if not windows:
            details.append(
                f"{who}: {USAGE_TOKEN_EXPIRED}" if dv == USAGE_TOKEN_EXPIRED else f"{who}: usage unavailable"
            )
            continue

        label, pct, resets_at = max(
            windows,
            key=lambda w: (w[1] - ceiling_gates.for_label(w[0]), w[1]),
        )
        rate_limit_type = "five_hour" if label == "5h" else "seven_day"
        reset_ts = parse_reset_ts(resets_at) if resets_at else None
        resets_at_iso = resets_at if reset_ts is not None else None
        resets_at_epoch = int(reset_ts) if reset_ts is not None else None
        quota_hits.append(
            (
                reset_ts if reset_ts is not None else float("inf"),
                rate_limit_type,
                resets_at_iso,
                resets_at_epoch,
            )
        )
        reset_note = f", resets {resets_at_iso}" if resets_at_iso else ""
        details.append(f"{who}: {label} {pct:.10g}%{reset_note}")

    if not quota_hits:
        return None

    _, rate_limit_type, resets_at_iso, resets_at_epoch = min(quota_hits, key=lambda item: item[0])
    detail_str = "; ".join(details)
    message = (
        "Claude usage limit reached (ccswap run --fail-closed: no account has room"
        + (f"; {detail_str}" if detail_str else "")
        + ")."
    )
    return FailClosedQuotaSummary(
        rate_limit_type=rate_limit_type,
        resets_at_iso=resets_at_iso,
        resets_at_epoch=resets_at_epoch,
        message=message,
    )


def serve_fail_closed_stream_json(
    summary: FailClosedQuotaSummary,
    *,
    session_id: str | None = None,
    stdin: IO[str] | None = None,
    stdout: IO[str] | None = None,
) -> int:
    """Handle one Claude Agent SDK ``stream-json`` session for a fail-closed quota block.

    Answers ``initialize`` and ``get_usage`` control requests (reporting 100%
    utilization on the blocking window with the earliest reset time) and, on a
    ``user`` turn, emits ``system:init``, a rejected ``rate_limit_event``, and
    a 429 error ``result`` before exiting 0.
    """
    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = stdout if stdout is not None else sys.stdout

    def send(payload: dict) -> bool:
        try:
            out_stream.write(json.dumps(payload, separators=(",", ":")) + "\n")
            out_stream.flush()
            return True
        except (BrokenPipeError, OSError):
            return False

    try:
        for raw_line in in_stream:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(msg, dict):
                continue

            msg_type = msg.get("type")
            if msg_type == "control_request":
                req_id = msg.get("request_id")
                request = msg.get("request")
                subtype = request.get("subtype") if isinstance(request, dict) else None
                if subtype == "initialize":
                    ok = send(
                        {
                            "type": "control_response",
                            "response": {
                                "subtype": "success",
                                "request_id": req_id,
                                "response": {
                                    "commands": [],
                                    "agents": [],
                                    "models": [],
                                    "output_style": "default",
                                    "available_output_styles": ["default"],
                                    "account": {
                                        "tokenSource": "oauth",
                                        "apiProvider": "firstParty",
                                    },
                                },
                            },
                        }
                    )
                elif subtype == "get_usage":
                    ok = send(
                        {
                            "type": "control_response",
                            "response": {
                                "subtype": "success",
                                "request_id": req_id,
                                "response": {
                                    "session": {},
                                    "rate_limits_available": True,
                                    "rate_limits": {
                                        summary.rate_limit_type: {
                                            "utilization": 100,
                                            "resets_at": summary.resets_at_iso,
                                        }
                                    },
                                },
                            },
                        }
                    )
                elif subtype == "get_settings":
                    ok = send(
                        {
                            "type": "control_response",
                            "response": {
                                "subtype": "error",
                                "request_id": req_id,
                                "error": "Unsupported control request subtype: get_settings",
                            },
                        }
                    )
                else:
                    ok = send(
                        {
                            "type": "control_response",
                            "response": {
                                "subtype": "success",
                                "request_id": req_id,
                                "response": {},
                            },
                        }
                    )
                if not ok:
                    return 0
            elif msg_type == "user":
                sid = session_id or (
                    msg.get("session_id")
                    if isinstance(msg.get("session_id"), str) and msg.get("session_id")
                    else str(uuid.uuid4())
                )
                if not send(
                    {
                        "type": "system",
                        "subtype": "init",
                        "cwd": os.getcwd(),
                        "session_id": sid,
                        "tools": [],
                        "mcp_servers": [],
                        "model": "",
                        "permissionMode": "default",
                        "uuid": str(uuid.uuid4()),
                    }
                ):
                    return 0
                rate_limit_info: dict = {
                    "status": "rejected",
                    "rateLimitType": summary.rate_limit_type,
                    "utilization": 1.0,
                }
                if summary.resets_at_epoch is not None:
                    rate_limit_info["resetsAt"] = summary.resets_at_epoch
                if not send(
                    {
                        "type": "rate_limit_event",
                        "rate_limit_info": rate_limit_info,
                        "uuid": str(uuid.uuid4()),
                        "session_id": sid,
                    }
                ):
                    return 0
                send(
                    {
                        "type": "result",
                        "subtype": "success",
                        "is_error": True,
                        "duration_ms": 0,
                        "duration_api_ms": 0,
                        "num_turns": 0,
                        "result": summary.message,
                        "session_id": sid,
                        "total_cost_usd": 0,
                        "usage": {"input_tokens": 0, "output_tokens": 0},
                        "api_error_status": 429,
                        "uuid": str(uuid.uuid4()),
                    }
                )
                return 0
    except (BrokenPipeError, OSError):
        return 0
    return 0
