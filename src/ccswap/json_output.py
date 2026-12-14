"""Serialization helpers for ``--json`` structured output.

Centralizes the schema-v1 shapes so ``--list``/``--status``/``--switch`` agree on
field names (camelCase, matching the export envelope in transfer.py) and on how the
internal usage dict is projected to JSON. Callers build payloads here; the CLI does
the single ``json.dumps`` (see cli.py).
"""

from __future__ import annotations

import math
from datetime import datetime, timezone

from ccswap import oauth, pace, subscription
from ccswap.poll_policy import parse_reset_ts

# Bump only on a breaking change to any payload shape. Scripts key off this.
SCHEMA_VERSION = 1

# Sentinel entries that ``_collect_usage`` / ``_fetch_active_usage`` yield in place
# of a usage dict. Kept here (the serialization hub) so the human renderer and the
# JSON projection agree instead of scattering raw strings.
USAGE_NO_CREDENTIALS = "no credentials"
USAGE_TOKEN_EXPIRED = "token expired"
# API-key (``/login`` managed key) accounts have no subscription quota; usage is
# reported as this sentinel instead of being fetched from the OAuth usage API.
USAGE_API_KEY = "api key"
# The active account's macOS Keychain was unreadable (locked / denied / timeout)
# with no plaintext fallback — distinct from a genuinely empty slot, so the user
# isn't misled into an unnecessary re-login.
USAGE_KEYCHAIN_UNAVAILABLE = "keychain unavailable"
# The stored refresh-token lineage is dead (repeated ``invalid_grant``). The
# account is quarantined from fetching until a re-login (``cswap login`` / ``add``)
# replaces the credential; distinct from "token expired" (which Claude Code can
# refresh on its own) because only the user can fix it.
USAGE_RELOGIN_REQUIRED = "re-login needed"
# The profile oracle proved the live credential belongs to a DIFFERENT account
# than the slot's identity (foreign credential under a stale config — partial
# cross-machine sync or a mid-``/login`` poll). Its quota is not this slot's, so
# recording it would poison history and autoswitch decisions; distinct from
# "token expired" because holding is wrong here — a switch repairs the drift
# (stash the foreign credential, restore the slot's backup), so autoswitch
# should treat the active as unknown-headroom and fail over.
USAGE_FOREIGN_CREDENTIAL = "foreign credential"
USAGE_PILOT_EXPIRED = "pilot expired"
USAGE_REFRESH_CONFLICT = "refresh conflict"


def _window_to_json(entry: dict) -> dict:
    """Project a 5h/7d usage window to JSON, preserving raw ``resetsAt``.

    ``countdown``/``clock`` are recomputed from ``resets_at`` at serialization
    time (the store may serve a measurement hours after its fetch); entries
    without ``resets_at`` fall back to the fetch-time strings.
    """
    out: dict = {"pct": entry["pct"]}
    if "resets_at" in entry:
        out["resetsAt"] = entry["resets_at"]
    cell = oauth.fresh_reset_strings(entry)
    if cell:
        out["countdown"], out["clock"] = cell
    return out


def _pace_fields(entry: dict, fetched_at: float | None) -> dict:
    """Weekly-window pace fields (issue #125): additive, JSON-only.

    Emitted only when pace is computable and not suppressed (see
    ``ccswap.pace.compute_pace``). ``projectedExhaustionAt`` is a linear
    ETA — wide error bars against real, bursty usage — so it's kept out of
    every human-facing surface and only ever appears here.
    """
    if fetched_at is None:
        return {}
    result = pace.compute_pace(entry, fetched_at=fetched_at)
    if result is None:
        return {}
    out: dict = {
        "expectedPct": round(result.expected_pct, 1),
        "aheadOfPace": result.ahead,
    }
    eta = pace.projected_exhaustion_ts(result, fetched_at=fetched_at)
    if eta is not None:
        out["projectedExhaustionAt"] = (
            datetime.fromtimestamp(eta, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        )
    will_last = pace.will_last_to_reset(result)
    if will_last is not None:
        out["willLastToReset"] = will_last
    return out


def _weekly_window_to_json(entry: dict, fetched_at: float | None) -> dict:
    """A 7d/scoped window's JSON projection, with pace fields layered in."""
    out = _window_to_json(entry)
    out.update(_pace_fields(entry, fetched_at))
    return out


def _scoped_window_to_json(entry: dict, fetched_at: float | None) -> dict:
    """Project a scoped window, carrying its name and, for Antigravity, its
    ``window`` ("5h", "weekly", or a newer name Antigravity sends). Only
    weekly windows get weekly pace fields.

    ``probeAfter`` marks a row the header probe read as spent and keeps
    until then instead of asking again (``oauth._add_scoped_limits``). It
    survives export so a machine importing the reading keeps it too.
    """
    # Weekly pace only fits a 7-day window; an unknown Antigravity window gets none.
    if entry.get("window", "weekly") != "weekly":
        out = _window_to_json(entry)
    else:
        out = _weekly_window_to_json(entry, fetched_at)
    out["name"] = entry["name"]
    if "window" in entry:
        out["window"] = entry["window"]
    if "probe_after" in entry:
        out["probeAfter"] = entry["probe_after"]
    if "share" in entry:
        out["share"] = entry["share"]
    return out


def usage_to_json(usage: dict, fetched_at: float | None = None) -> dict:
    """Convert the internal usage dict to its camelCase JSON projection.

    Sub-keys are emitted only when present in the source (the API does not always
    return every window or pay-as-you-go spend). ``fetched_at`` is the
    measurement's fetch time; passing it adds pace fields to the weekly
    windows (``seven_day``, ``weekly``, ``scoped``) only — never ``five_hour``
    (issue #125).
    """
    out: dict = {}
    if "five_hour" in usage:
        out["fiveHour"] = _window_to_json(usage["five_hour"])
    if "seven_day" in usage:
        out["sevenDay"] = _weekly_window_to_json(usage["seven_day"], fetched_at)
    if "weekly" in usage:
        # Codex's canonical weekly window is the same 7-day cadence as
        # Claude's seven_day, so it earns the same pace fields.
        out["weekly"] = _weekly_window_to_json(usage["weekly"], fetched_at)
    if "reset_credits" in usage:
        resets = usage["reset_credits"]
        resets_out = {"available": resets["available"]}
        if "expires_at" in resets:
            resets_out["earliestExpiresAt"] = resets["expires_at"]
        out["resetCredits"] = resets_out
    if "credits" in usage:
        credits = usage["credits"]
        credits_out: dict = {}
        for source_key, target_key in (
            ("has_credits", "hasCredits"),
            ("unlimited", "unlimited"),
            ("limit_reached", "limitReached"),
            ("balance", "balance"),
            ("approx_local_messages", "approxLocalMessages"),
            ("approx_cloud_messages", "approxCloudMessages"),
        ):
            if source_key in credits:
                credits_out[target_key] = credits[source_key]
        out["credits"] = credits_out
    if "credit_allowance" in usage:
        allowance = usage["credit_allowance"]
        allowance_out: dict = {}
        for source_key, target_key in (
            ("limit_reached", "limitReached"),
            ("used", "used"),
            ("limit", "limit"),
            ("remaining", "remaining"),
            ("pct", "pct"),
        ):
            if source_key in allowance:
                allowance_out[target_key] = allowance[source_key]
        if "resets_at" in allowance:
            allowance_out["resetsAt"] = allowance["resets_at"]
        out["creditAllowance"] = allowance_out
    if "spend" in usage:
        spend = usage["spend"]
        spend_out: dict = {
            "used": spend["used"],
            "limit": spend["limit"],
            "pct": spend["pct"],
            "currency": spend["currency"],
        }
        if "resets_at" in spend:
            spend_out["resetsAt"] = spend["resets_at"]
        if spend.get("limit_reached"):
            spend_out["limitReached"] = True
        if spend.get("unlimited"):
            spend_out["unlimited"] = True
        cell = oauth.fresh_reset_strings(spend)
        if cell:
            spend_out["countdown"], spend_out["clock"] = cell
        out["spend"] = spend_out
    if "scoped" in usage:
        out["scoped"] = [_scoped_window_to_json(w, fetched_at) for w in usage["scoped"]]
    if isinstance(usage.get("spend_off"), dict):
        off = usage["spend_off"]
        out["spendOff"] = {"reason": off.get("reason"), "userDisabled": bool(off.get("user_disabled"))}
    if binding := oauth.current_binding(usage):
        out["binding"] = binding
    if early := oauth.recent_early_resets(usage):
        out["earlyResets"] = [
            {"window": e["window"], "due": e["due"], "seenAt": e["seen_at"]}
            for e in early
        ]
    # A setup-token header-probe reading: its completeness and any refusal
    # decide whether it may gate auto-switching, so both survive export.
    if usage.get("source") == oauth.USAGE_SOURCE_HEADERS:
        out["source"] = oauth.USAGE_SOURCE_HEADERS
    rejected = usage.get("rejected")
    if isinstance(rejected, dict):
        out["rejected"] = {
            "retryAfterS": rejected.get("retry_after_s"),
            "resetsAt": rejected.get("resets_at"),
        }
    return out


_DURATION_5H_S = 5 * 3600
_DURATION_7D_S = 7 * 24 * 3600
_DURATION_30D_S = 30 * 24 * 3600


def usage_windows(usage: dict, fetched_at: float | None = None) -> list[dict]:
    """Every quota window of an internal usage dict as one uniform list.

    Reads the internal dict, not ``usage_to_json``: the JSON scoped rows drop
    Antigravity's ``group`` and ``bucket_id``. ``spend`` and ``credits`` have no
    fixed period, so they stay in ``usage``.
    """
    out: list[dict] = []

    def add(wid: str, label: str, entry: dict, duration: int | None, scope: dict | None) -> None:
        body = (
            _weekly_window_to_json(entry, fetched_at)
            if duration == _DURATION_7D_S
            else _window_to_json(entry)
        )
        out.append(
            {"id": wid, "label": label, "pct": body.pop("pct"), **body,
             "durationS": duration, "scope": scope}
        )

    if "five_hour" in usage:
        add("5h", "5h", usage["five_hour"], _DURATION_5H_S, None)
    if "seven_day" in usage:
        add("7d", "7d", usage["seven_day"], _DURATION_7D_S, None)
    if "weekly" in usage:
        add("weekly", "Weekly", usage["weekly"], _DURATION_7D_S, None)
    for entry in usage.get("scoped", ()):
        # An Antigravity window we don't know has no known length: null, and no weekly pace.
        duration = {
            "5h": _DURATION_5H_S,
            "weekly": _DURATION_7D_S,
            "30d": _DURATION_30D_S,
        }.get(entry.get("window", "weekly"))
        if "group" in entry:
            window = entry.get("window", "weekly")
            # Groups can share a bucket, so the group is part of the id.
            add(f"{entry['group']}/{entry['bucket_id']}/{window}", entry["name"], entry, duration,
                {"group": entry["group"], "bucket": entry.get("bucket_name")})
        else:
            add(f"model:{entry['name']}", entry["name"], entry, duration,
                {"model": entry["name"]})
    return out


def _is_number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _window_from_json(window: object, label: str, nullable: bool = False) -> dict:
    """One JSON window back to the internal shape, fetch-time strings rebuilt.

    ``nullable`` admits ``"pct": null``, which :func:`usage_to_json` emits for
    a 5h/7d window the API reported without a utilization figure.
    """
    if not isinstance(window, dict):
        raise ValueError(f"{label} must be an object")
    pct = window.get("pct")
    if nullable and "pct" in window and pct is None:
        pct_value = None
    elif _is_number(pct) and pct >= 0:
        pct_value = float(pct)
    else:
        raise ValueError(
            f"{label}.pct must be a non-negative number{' or null' if nullable else ''}"
        )
    out: dict = {"pct": pct_value}
    resets_at = window.get("resetsAt")
    if resets_at is not None:
        if not isinstance(resets_at, str):
            raise ValueError(f"{label}.resetsAt must be an ISO-8601 string")
        try:
            out["countdown"], out["clock"] = oauth.format_reset(resets_at)
        except (ValueError, TypeError):
            raise ValueError(f"{label}.resetsAt is not an ISO-8601 time: {resets_at!r}")
        out["resets_at"] = resets_at
    return out


def usage_from_json(usage: object) -> dict:
    """Read a ``usage`` object from ``list --json`` back into the internal dict.

    The inverse of :func:`usage_to_json` for what the API measured: ``pct``,
    ``resetsAt``, the spend amounts and the scoped model names. Everything
    derived at serialization (countdown, clock, pace fields) is dropped, and
    the fetch-time strings are rebuilt from ``resets_at``, which gives the
    shape :func:`oauth.build_usage_result` stores. A 5h/7d window's ``pct``
    may be ``null`` (reported without a figure), except in a ``source:
    headers`` document, which the probe never produces that way. Raises
    ``ValueError`` on anything malformed, so an importer can refuse a
    document before writing any of it.
    """
    if not isinstance(usage, dict):
        raise ValueError("usage must be an object")
    out: dict = {}
    if "fiveHour" in usage:
        out["five_hour"] = _window_from_json(
            usage["fiveHour"], "fiveHour", nullable=True
        )
    if "sevenDay" in usage:
        out["seven_day"] = _window_from_json(
            usage["sevenDay"], "sevenDay", nullable=True
        )
    if "spend" in usage:
        spend = usage["spend"]
        if not isinstance(spend, dict):
            raise ValueError("spend must be an object")
        unlimited = spend.get("unlimited") is True
        if "unlimited" in spend and not isinstance(spend["unlimited"], bool):
            raise ValueError("spend.unlimited must be a boolean")
        out_spend = _window_from_json(spend, "spend", nullable=unlimited)
        if not _is_number(spend.get("used")):
            raise ValueError("spend.used must be a number")
        out_spend["used"] = float(spend["used"])
        if unlimited and spend.get("limit") is None:
            out_spend["limit"] = None
            out_spend["unlimited"] = True
        else:
            if not _is_number(spend.get("limit")):
                raise ValueError("spend.limit must be a number")
            out_spend["limit"] = float(spend["limit"])
        if not isinstance(spend.get("currency"), str):
            raise ValueError("spend.currency must be a string")
        out_spend["currency"] = spend["currency"]
        if "limitReached" in spend:
            if not isinstance(spend["limitReached"], bool):
                raise ValueError("spend.limitReached must be a boolean")
            if spend["limitReached"]:
                out_spend["limit_reached"] = True
        out["spend"] = out_spend
    if "scoped" in usage:
        if not isinstance(usage["scoped"], list):
            raise ValueError("scoped must be a list")
        scoped = []
        for i, window in enumerate(usage["scoped"]):
            label = f"scoped[{i}]"
            entry = _window_from_json(window, label)
            name = window.get("name")
            if not isinstance(name, str) or not name:
                raise ValueError(f"{label}.name must be a non-empty string")
            probe_after = window.get("probeAfter")
            if probe_after is not None:
                if not isinstance(probe_after, str) or parse_reset_ts(probe_after) is None:
                    raise ValueError(f"{label}.probeAfter must be an ISO-8601 time")
                entry["probe_after"] = probe_after
            share = window.get("share")
            if share is not None:
                if not _is_number(share) or not 0 <= share <= 100:
                    raise ValueError(f"{label}.share must be a number from 0 to 100")
                entry["share"] = float(share)
            scoped.append({"name": name, **entry})
        out["scoped"] = scoped
    if "spendOff" in usage:
        off = usage["spendOff"]
        if not isinstance(off, dict):
            raise ValueError("spendOff must be an object")
        reason = off.get("reason")
        if reason is not None and not isinstance(reason, str):
            raise ValueError("spendOff.reason must be a string or null")
        if not isinstance(off.get("userDisabled"), bool):
            raise ValueError("spendOff.userDisabled must be a boolean")
        out["spend_off"] = {"reason": reason, "user_disabled": off["userDisabled"]}
    if "binding" in usage:
        if not isinstance(usage["binding"], str) or not usage["binding"]:
            raise ValueError("binding must be a non-empty string")
        out["binding"] = usage["binding"]
    if "earlyResets" in usage:
        early = usage["earlyResets"]
        if not isinstance(early, list):
            raise ValueError("earlyResets must be a list")
        out["early_resets"] = []
        for i, item in enumerate(early):
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("window"), str)
                or not isinstance(item.get("due"), str)
                or parse_reset_ts(item["due"]) is None
                or not _is_number(item.get("seenAt"))
            ):
                raise ValueError(f"earlyResets[{i}] needs window, due and seenAt")
            out["early_resets"].append(
                {"window": item["window"], "due": item["due"], "seen_at": float(item["seenAt"])}
            )
    if "rejected" in usage:
        rejected = usage["rejected"]
        if not isinstance(rejected, dict):
            raise ValueError("rejected must be an object")
        retry_after = rejected.get("retryAfterS")
        if retry_after is not None and not _is_number(retry_after):
            raise ValueError("rejected.retryAfterS must be a number or null")
        resets_at = rejected.get("resetsAt")
        if resets_at is not None and not isinstance(resets_at, str):
            raise ValueError("rejected.resetsAt must be an ISO-8601 string or null")
        out["rejected"] = {"retry_after_s": retry_after, "resets_at": resets_at}
    if not out:
        raise ValueError("usage carries no windows")
    if usage.get("source") == oauth.USAGE_SOURCE_HEADERS:
        # The header probe never reports a window without a figure, and one
        # would pass the completeness check while contributing no window.
        for key, label in (("five_hour", "fiveHour"), ("seven_day", "sevenDay")):
            if key in out and out[key]["pct"] is None:
                raise ValueError(f"{label}.pct cannot be null in a headers reading")
        out["source"] = oauth.USAGE_SOURCE_HEADERS
    return out


def usage_fields(
    entry: dict | str | None, fetched_at: float | None = None
) -> tuple[str, dict | None]:
    """Map a collected usage entry to ``(usageStatus, usage|None)``.

    A collected entry is one of: a usage dict, the ``USAGE_TOKEN_EXPIRED`` sentinel
    (active token expired and the refresh was deferred this pass — lock
    contention, unattributable lineage, or a failed persist; retried
    automatically — or a live session's credential refused, which only that
    session may renew), the ``USAGE_API_KEY`` sentinel
    (managed API-key account, no subscription quota), the
    ``USAGE_KEYCHAIN_UNAVAILABLE`` sentinel (active Keychain unreadable), the
    ``USAGE_FOREIGN_CREDENTIAL`` sentinel (live credential proven to belong to
    another account; usage suppressed, a switch repairs the drift), the
    ``USAGE_NO_CREDENTIALS`` sentinel, or ``None`` (fetch failed). ``fetched_at``
    is forwarded to ``usage_to_json`` for the weekly pace fields (issue #125).
    """
    if isinstance(entry, dict):
        return "ok", usage_to_json(entry, fetched_at)
    if entry == USAGE_TOKEN_EXPIRED:
        return "token_expired", None
    if entry == USAGE_API_KEY:
        return "api_key", None
    if entry == USAGE_KEYCHAIN_UNAVAILABLE:
        return "keychain_unavailable", None
    if entry == USAGE_RELOGIN_REQUIRED:
        return "relogin_required", None
    if entry == USAGE_FOREIGN_CREDENTIAL:
        return "foreign_credential", None
    if entry == USAGE_PILOT_EXPIRED:
        return "pilot_expired", None
    if entry == USAGE_REFRESH_CONFLICT:
        return "refresh_conflict", None
    if isinstance(entry, str):
        return "no_credentials", None
    return "unavailable", None


def account_ref(number: int | None, email: str) -> dict:
    """A minimal account reference, used for switch ``from``/``to``."""
    return {"number": number, "email": email}


def usage_freshness_fields(
    fetched_at: float | None, age_s: float | None
) -> dict:
    """Additive ``usageFetchedAt``/``usageAgeSeconds`` fields describing how
    old the served ``usage`` measurement is (the store may serve last-good
    data on fetch failure). Emitted under these names only alongside a
    non-null ``usage``; ``last_good_usage_fields`` reuses them renamed to
    ``lastGoodFetchedAt``/``lastGoodAgeSeconds`` for null-``usage`` rows."""
    if fetched_at is None:
        return {}
    fields: dict = {"usageFetchedAt": _timestamp(fetched_at)}
    if age_s is not None:
        fields["usageAgeSeconds"] = round(age_s, 1)
    return fields


def _timestamp(epoch_s: float) -> str:
    return (
        datetime.fromtimestamp(epoch_s, tz=timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def usage_failure_fields(
    status: str, last_error: str | None, backoff_until: float | None
) -> dict:
    """Additive ``usageError``/``usageRetryAt`` fields for a row that is
    ``unavailable`` with nothing else to say for itself: the last fetch
    failure by kind (``http-429``, ``timeout``, ...) and, while the store is
    backing off from it, when the next attempt is due. Every other status
    already explains the null ``usage``, so nothing is added to it."""
    if status != "unavailable" or not last_error:
        return {}
    out = {"usageError": last_error}
    if backoff_until is not None:
        out["usageRetryAt"] = _timestamp(backoff_until)
    return out


def usage_schedule_fields(
    next_poll_at: float | None,
    last_429_at: float | None,
    backoff_until: float | None,
) -> dict:
    """Additive refresh-schedule fields for a Claude row, whatever its
    ``usageStatus``: when the next fetch is due, the last usage-endpoint 429,
    and the live failure backoff (the same value as ``usageRetryAt``)."""
    out = {}
    for key, epoch_s in (
        ("usageNextPollAt", next_poll_at),
        ("usageLast429At", last_429_at),
        ("usageBackoffUntil", backoff_until),
    ):
        if epoch_s is not None:
            out[key] = _timestamp(epoch_s)
    return out


def last_good_usage_fields(
    usage: dict | None, fetched_at: float | None, age_s: float | None
) -> dict:
    """Display-grade last-good usage, separate from decision-grade ``usage``."""
    if not isinstance(usage, dict) or fetched_at is None:
        return {}
    freshness = usage_freshness_fields(fetched_at, age_s)
    out = {
        "lastGoodUsage": usage_to_json(usage, fetched_at),
        "lastGoodFetchedAt": freshness["usageFetchedAt"],
    }
    if "usageAgeSeconds" in freshness:
        out["lastGoodAgeSeconds"] = freshness["usageAgeSeconds"]
    return out


def subscription_plan_fields(record: dict) -> dict:
    """JSON for a stored plan record: label, raw fields, expiry, and age.

    ``fetchedAt`` is always present, so a script can tell a plan fetched this
    morning from one that has not refreshed in days and decide for itself how
    far to trust ``expired``.
    """
    plan = record["plan"]
    fields = {
        "label": subscription.plan_label(plan),
        "tier": plan["tier"],
    }
    for key in ("organizationType", "billingType", "subscriptionStatus"):
        if key in plan:
            fields[key] = plan[key]
    name = plan.get("planDisplayName")
    if isinstance(name, str) and name:
        fields["planDisplayName"] = name
    fields["expired"] = subscription.is_expired(plan)
    fields["fetchedAt"] = _timestamp(record["fetchedAt"])
    return fields


def account_row(
    number: int,
    email: str,
    org_name: str,
    org_uuid: str,
    active: bool,
    usage_entry: dict | str | None,
    *,
    usage_fetched_at: float | None = None,
    usage_age_s: float | None = None,
    last_good_usage: dict | None = None,
    last_error: str | None = None,
    backoff_until: float | None = None,
    next_poll_at: float | None = None,
    last_429_at: float | None = None,
    alias: str = "",
    disabled: bool = False,
    standby: bool = False,
    login_expires_at: str | None = None,
    subscription_plan: dict | None = None,
    use_plan: dict | None = None,
) -> dict:
    """A full account row for ``--list``. ``backoff_until`` is the live
    backoff only; a lapsed one is the caller's to withhold."""
    usage_extra = usage_row_fields(
        usage_entry, usage_fetched_at=usage_fetched_at, usage_age_s=usage_age_s,
        last_good_usage=last_good_usage, last_error=last_error,
        backoff_until=backoff_until,
    )
    row = {
        "number": number,
        "email": email,
        "organizationName": org_name,
        "organizationUuid": org_uuid,
        "isOrganization": bool(org_uuid),
        "active": active,
        "usageStatus": usage_extra.pop("usageStatus"),
        "usage": usage_extra.pop("usage"),
    }
    if alias:
        row["alias"] = alias
    # Additive field: present only when the slot is held out of rotation, so
    # existing consumers keying on the base schema are unaffected.
    if disabled:
        row["disabled"] = True
    row["standby"] = standby
    # Additive field: when the stored login records the expiry of its refresh
    # token (see ``oauth.login_expires_at_iso``), scripts can warn ahead of the
    # ``relogin_required`` that follows; absent when the login carries none.
    if login_expires_at:
        row["loginExpiresAt"] = login_expires_at
    # Additive field: the slot's subscription plan once one has been fetched
    # (see ``subscription``); a slot never fetched emits no key at all.
    if subscription_plan:
        row["plan"] = subscription_plan_fields(subscription_plan)
    # Additive field: the account's label in the use plan (``use_plan``).
    if use_plan:
        until = use_plan["until"]
        unused = use_plan["unused_pct"]
        row["usePlan"] = {
            "state": use_plan["state"],
            "until": None if until is None else _timestamp(until),
            "unusedPct": None if unused is None else round(unused, 1),
        }
    row.update(usage_extra)
    row.update(usage_schedule_fields(next_poll_at, last_429_at, backoff_until))
    return row


def usage_row_fields(
    usage_entry: dict | str | None,
    *,
    usage_fetched_at: float | None = None,
    usage_age_s: float | None = None,
    last_good_usage: dict | None = None,
    last_error: str | None = None,
    backoff_until: float | None = None,
) -> dict:
    """The usage part of a ``list --json`` row, shared by every provider:
    ``usageStatus``/``usage`` plus the freshness, last-good and failure
    fields. ``usage_entry`` is the decision-grade value
    (``UsageEntry.decision_value()``)."""
    status, usage = usage_fields(usage_entry, usage_fetched_at)
    row: dict = {"usageStatus": status, "usage": usage}
    # Same source rule as the row itself: decision-grade first, then last-good.
    if isinstance(usage_entry, dict):
        row["windows"] = usage_windows(usage_entry, usage_fetched_at)
        row["windowsSource"] = "usage"
    elif isinstance(last_good_usage, dict) and usage_fetched_at is not None:
        row["windows"] = usage_windows(last_good_usage, usage_fetched_at)
        row["windowsSource"] = "lastGood"
    else:
        row["windows"] = []
        row["windowsSource"] = None
    if usage is not None:
        row.update(usage_freshness_fields(usage_fetched_at, usage_age_s))
    else:
        row.update(
            last_good_usage_fields(
                last_good_usage, usage_fetched_at, usage_age_s
            )
        )
        row.update(usage_failure_fields(status, last_error, backoff_until))
    return row


def provider_entry(spec, section: dict | None, error: str | None = None) -> dict:
    """One ``providers[]`` item; a failed provider has no section."""
    caps = spec.capabilities
    section = section or {}
    return {
        "id": spec.id,
        "label": spec.label,
        "schemaVersion": SCHEMA_VERSION,
        "capabilities": {
            "switch": caps.switch,
            "strategies": list(caps.strategies),
            "disable": caps.disable,
            "autoSwitch": caps.auto_switch,
            "restartAfterSwitch": caps.restart_after_switch,
            "sessionMode": caps.session_mode,
        },
        "activeAccountNumber": section.get("activeAccountNumber"),
        "accounts": section.get("accounts", []),
        # A section can list saved accounts and still carry why it is degraded (#56).
        "error": error if error is not None else section.get("error"),
    }


def error_envelope(exc: Exception) -> dict:
    """The structured error payload emitted on a handled ClaudeSwitchError."""
    return {
        "schemaVersion": SCHEMA_VERSION,
        "error": {"type": type(exc).__name__, "message": str(exc)},
    }
