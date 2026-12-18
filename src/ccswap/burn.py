"""Cross-provider expiring-credit burn evaluator and read-only snapshot readers.

Pure evaluation: ``evaluate_burn`` consumes ``AccountsSnapshot`` objects,
settings, persisted ``BurnState``, and a ``now`` timestamp, and never performs
network or disk I/O. Read-only disk snapshot helpers allow the ``ccswap auto``
burn coordinator and ``--cached`` CLI views to read cached usage without
mutating credentials, reconciling Antigravity conflicts, or touching instance-
local Codex caches.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ccswap import agy_autoswitch, codex_autoswitch, oauth, pace
from ccswap.burn_state import BurnState
from ccswap.codex_usage_store import read_usage as read_codex_usage
from ccswap.models import AccountSnapshot, AccountsSnapshot
from ccswap.poll_policy import parse_reset_ts, weekly_capped
from ccswap.settings import (
    AutoSwitchSettings,
    BurnPeer,
    BurnSettings,
    effective_model_names,
    gate_thresholds,
    parse_window_selection,
    weekly_cap_map,
)
from ccswap.usage_store import UsageEntry, UsageRecovery, UsageStore

_logger = logging.getLogger("ccswap")

# Floor remaining days at 6 hours so the final minutes of a cycle do not
# divide by near-zero and distort urgency comparisons.
MIN_DAYS_LEFT = 0.25


@dataclass(frozen=True)
class AccountBurnScore:
    """Burn evaluation for one account inside a configured peer's provider."""

    number: str
    email: str
    usable: bool
    urgent: bool = False
    urgency: float = 0.0
    projected_unused_pct: float = 0.0
    used_pct: float | None = None
    remaining_pct: float | None = None
    resets_at: float | None = None
    days_left: float | None = None
    unusable_reason: str | None = None


@dataclass(frozen=True)
class PeerEvaluation:
    """Aggregated burn evaluation for one opt-in peer."""

    peer: BurnPeer
    usable: bool
    t3_eligible: bool = True
    t3_reason: str | None = None
    urgent: bool = False
    urgency: float = 0.0
    projected_unused_pct: float = 0.0
    remaining_pct: float | None = None
    resets_at: float | None = None
    days_left: float | None = None
    driving_account: AccountBurnScore | None = None
    unusable_reason: str | None = None
    accounts: tuple[AccountBurnScore, ...] = ()

    @property
    def eligible(self) -> bool:
        return self.usable and self.t3_eligible

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.peer.id,
            "provider": self.peer.provider,
            "instanceId": self.peer.instance_id,
            "model": self.peer.model,
            "usable": self.usable,
            "t3Eligible": self.t3_eligible,
            "t3Reason": self.t3_reason,
            "urgent": self.urgent,
            "urgency": round(self.urgency, 2),
            "projectedUnusedPct": round(self.projected_unused_pct, 2),
            "remainingPct": round(self.remaining_pct, 2) if self.remaining_pct is not None else None,
            "daysLeft": round(self.days_left, 3) if self.days_left is not None else None,
            "resetsAt": self.resets_at,
            "drivingAccount": (
                {
                    "number": self.driving_account.number,
                    "email": self.driving_account.email,
                    "advisory": True,
                }
                if self.driving_account is not None
                else None
            ),
            "unusableReason": self.unusable_reason,
        }


@dataclass(frozen=True)
class BurnDecision:
    """Outcome of a single cross-provider burn ranking pass."""

    status: str  # "active" | "home" | "held-hysteresis" | "disabled" | "no-usable-peers"
    primary: BurnPeer | None
    fallback: BurnPeer | None
    evaluations: tuple[PeerEvaluation, ...]
    reason: str
    switched: bool = False

    def to_json(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "primary": self.primary.id if self.primary else None,
            "fallback": self.fallback.id if self.fallback else None,
            "switched": self.switched,
            "reason": self.reason,
            "peers": [ev.to_json() for ev in self.evaluations],
        }


def _running_window(window: object, now: float) -> tuple[float, float, dict] | None:
    """Return ``(used_pct, reset_ts, window_dict)`` if ``window`` is active and valid."""
    if not isinstance(window, dict):
        return None
    pct = window.get("pct")
    if isinstance(pct, bool) or not isinstance(pct, (int, float)):
        return None
    reset_ts = parse_reset_ts(window.get("resets_at"))
    if reset_ts is None or reset_ts <= now:
        return None
    return (float(pct), reset_ts, window)


def _score_weekly_window(
    acc: AccountSnapshot,
    window: dict,
    used_pct: float,
    reset_ts: float,
    fetched_at: float,
    now: float,
    min_unused_pct: float,
) -> AccountBurnScore:
    remaining_pct = max(0.0, min(100.0, 100.0 - used_pct))
    days_left = max((reset_ts - now) / 86400.0, MIN_DAYS_LEFT)
    pace_result = pace.compute_pace(window, fetched_at=fetched_at)
    if pace_result is None:
        projected_unused = 0.0
        urgency = 0.0
        urgent = False
    else:
        projected_total = pace.projected_total_pct(pace_result)
        projected_unused = max(0.0, 100.0 - projected_total)
        urgency = projected_unused / days_left
        urgent = projected_unused >= min_unused_pct
    return AccountBurnScore(
        number=acc.number,
        email=acc.email,
        usable=True,
        urgent=urgent,
        urgency=urgency,
        projected_unused_pct=projected_unused,
        used_pct=used_pct,
        remaining_pct=remaining_pct,
        resets_at=reset_ts,
        days_left=days_left,
    )


def _unusable(acc: AccountSnapshot, reason: str) -> AccountBurnScore:
    return AccountBurnScore(number=acc.number, email=acc.email, usable=False, unusable_reason=reason)


def _score_claude_account(
    acc: AccountSnapshot,
    peer: BurnPeer,
    auto: AutoSwitchSettings,
    burn: BurnSettings,
    now: float,
) -> AccountBurnScore:
    if acc.disabled:
        return _unusable(acc, "disabled")
    if acc.standby:
        return _unusable(acc, "standby")
    if acc.kind == "api_key":
        return _unusable(acc, "api-key")
    decision_val = acc.usage.decision_value()
    if not isinstance(decision_val, dict) or acc.usage.fetched_at is None:
        return _unusable(acc, str(decision_val) if isinstance(decision_val, str) else "stale-or-missing")

    caps = weekly_cap_map(auto.weekly_caps)
    capped_usage = weekly_capped(decision_val, caps.get(acc.number))
    rejected = capped_usage.get("rejected")
    if isinstance(rejected, dict):
        lifts = parse_reset_ts(rejected.get("resets_at"))
        if lifts is None or lifts > now:
            return _unusable(acc, "rejected")

    gates = gate_thresholds(auto)
    models = effective_model_names(auto)
    windows = parse_window_selection(auto.windows)
    for label, pct, resets_at in oauth.relevant_windows(capped_usage, models, windows):
        if label == "rejected":
            continue
        reset_ts = parse_reset_ts(resets_at)
        if reset_ts is not None and reset_ts <= now:
            continue
        if pct >= gates.for_label(label):
            return _unusable(acc, f"gate-blocked:{label}")

    raw_seven = _running_window(decision_val.get("seven_day"), now)
    if raw_seven is not None and raw_seven[0] >= 100.0:
        return _unusable(acc, "weekly-full")

    target_window: tuple[float, float, dict] | None = None
    if peer.model_window:
        scoped = capped_usage.get("scoped")
        if isinstance(scoped, list):
            wanted = peer.model_window.strip().lower()
            for item in scoped:
                if isinstance(item, dict) and str(item.get("name", "")).strip().lower() == wanted:
                    target_window = _running_window(item, now)
                    break
        if target_window is None:
            return _unusable(acc, f"missing-model-window:{peer.model_window}")
    else:
        target_window = _running_window(capped_usage.get("seven_day"), now)
        if target_window is None:
            return _unusable(acc, "no-running-weekly")

    used_pct, reset_ts, win_dict = target_window
    if used_pct >= gates.for_label("7d"):
        return _unusable(acc, "gate-blocked:7d")
    return _score_weekly_window(
        acc, win_dict, used_pct, reset_ts, acc.usage.fetched_at, now, burn.min_unused_pct
    )


def _score_codex_account(
    acc: AccountSnapshot,
    auto: AutoSwitchSettings,
    burn: BurnSettings,
    now: float,
) -> AccountBurnScore:
    if acc.disabled:
        return _unusable(acc, "disabled")
    if acc.standby:
        return _unusable(acc, "standby")
    if acc.kind == "api_key":
        return _unusable(acc, "api-key")
    if not acc.switchable:
        return _unusable(acc, "not-switchable")
    decision_val = acc.usage.decision_value()
    if not isinstance(decision_val, dict) or acc.usage.fetched_at is None:
        return _unusable(acc, str(decision_val) if isinstance(decision_val, str) else "stale-or-missing")

    gates = codex_autoswitch._codex_gates(auto, "codex")
    five = _running_window(decision_val.get("five_hour"), now)
    if five is not None and five[0] >= gates.get("5h", auto.threshold):
        return _unusable(acc, "gate-blocked:5h")
    weekly = _running_window(decision_val.get("weekly"), now)
    if weekly is None:
        return _unusable(acc, "no-running-weekly")
    used_pct, reset_ts, win_dict = weekly
    if used_pct >= gates.get("weekly", auto.threshold):
        return _unusable(acc, "gate-blocked:weekly")
    return _score_weekly_window(
        acc, win_dict, used_pct, reset_ts, acc.usage.fetched_at, now, burn.min_unused_pct
    )


def _score_agy_account(
    acc: AccountSnapshot,
    auto: AutoSwitchSettings,
    burn: BurnSettings,
    now: float,
) -> AccountBurnScore:
    if acc.disabled:
        return _unusable(acc, "disabled")
    if acc.standby:
        return _unusable(acc, "standby")
    if acc.usage.recovery is not None:
        return _unusable(acc, "recovery-required")
    fetched_at = acc.usage.fetched_at
    if fetched_at is None or not isinstance(acc.usage.last_good, dict):
        return _unusable(acc, "stale-or-missing")
    age_s = acc.usage.age_s if acc.usage.age_s is not None else max(0.0, now - fetched_at)
    if age_s > agy_autoswitch.MAX_USAGE_AGE_S or (now - fetched_at) > agy_autoswitch.MAX_USAGE_AGE_S:
        return _unusable(acc, "stale-reading")

    gates = codex_autoswitch._codex_gates(auto, "agy")
    wins = agy_autoswitch.gemini_windows(acc.usage.last_good, now)
    weekly_tuple: tuple[float, float, dict] | None = None
    for label, used_pct, resets_at in wins:
        if label == "5h" and used_pct >= gates.get("5h", auto.threshold):
            return _unusable(acc, "gate-blocked:5h")
        if label == "Weekly":
            reset_ts = parse_reset_ts(resets_at)
            if reset_ts is not None and reset_ts > now:
                if used_pct >= gates.get("weekly", auto.threshold):
                    return _unusable(acc, "gate-blocked:weekly")
                weekly_tuple = (used_pct, reset_ts, {"pct": used_pct, "resets_at": resets_at})
    if weekly_tuple is None:
        return _unusable(acc, "no-running-weekly")
    used_pct, reset_ts, win_dict = weekly_tuple
    return _score_weekly_window(
        acc, win_dict, used_pct, reset_ts, fetched_at, now, burn.min_unused_pct
    )


def evaluate_peer(
    peer: BurnPeer,
    snapshot: AccountsSnapshot | None,
    auto: AutoSwitchSettings,
    burn: BurnSettings,
    now: float,
    *,
    t3_eligible: bool = True,
    t3_reason: str | None = None,
) -> PeerEvaluation:
    """Evaluate one configured peer against its provider's accounts snapshot."""
    if snapshot is None or not snapshot.accounts:
        return PeerEvaluation(
            peer=peer,
            usable=False,
            t3_eligible=t3_eligible,
            t3_reason=t3_reason,
            unusable_reason="no-accounts",
        )
    scored: list[AccountBurnScore] = []
    for acc in snapshot.accounts:
        if peer.provider == "claude":
            scored.append(_score_claude_account(acc, peer, auto, burn, now))
        elif peer.provider == "codex":
            scored.append(_score_codex_account(acc, auto, burn, now))
        elif peer.provider == "agy":
            scored.append(_score_agy_account(acc, auto, burn, now))
        else:
            scored.append(_unusable(acc, f"unsupported-provider:{peer.provider}"))
    usable_accounts = [s for s in scored if s.usable]
    if not usable_accounts:
        reasons = sorted({s.unusable_reason or "unusable" for s in scored})
        return PeerEvaluation(
            peer=peer,
            usable=False,
            t3_eligible=t3_eligible,
            t3_reason=t3_reason,
            unusable_reason=", ".join(reasons),
            accounts=tuple(scored),
        )
    winner = max(
        usable_accounts,
        key=lambda s: (
            s.urgent,
            s.urgency,
            s.projected_unused_pct,
            -(s.resets_at if s.resets_at is not None else float("inf")),
        ),
    )
    return PeerEvaluation(
        peer=peer,
        usable=True,
        t3_eligible=t3_eligible,
        t3_reason=t3_reason,
        urgent=winner.urgent,
        urgency=winner.urgency,
        projected_unused_pct=winner.projected_unused_pct,
        remaining_pct=winner.remaining_pct,
        resets_at=winner.resets_at,
        days_left=winner.days_left,
        driving_account=winner,
        accounts=tuple(scored),
    )


def evaluate_burn(
    burn: BurnSettings,
    auto: AutoSwitchSettings,
    snapshots: Mapping[str, AccountsSnapshot | None],
    state: BurnState,
    now: float,
    *,
    t3_eligibility: Mapping[str, tuple[bool, str | None]] | None = None,
) -> BurnDecision:
    """Rank opt-in peers, finalize primary with hysteresis, then pick distinct fallback."""
    peer_index = {p.id: idx for idx, p in enumerate(burn.peers)}
    evaluations = tuple(
        evaluate_peer(
            peer,
            snapshots.get(peer.provider),
            auto,
            burn,
            now,
            t3_eligible=t3_eligibility[peer.id][0] if t3_eligibility and peer.id in t3_eligibility else True,
            t3_reason=t3_eligibility[peer.id][1] if t3_eligibility and peer.id in t3_eligibility else None,
        )
        for peer in burn.peers
    )

    if not burn.enabled:
        return BurnDecision(
            status="disabled",
            primary=None,
            fallback=None,
            evaluations=evaluations,
            reason="burn routing disabled",
        )
    if len(burn.peers) < 2:
        return BurnDecision(
            status="disabled",
            primary=None,
            fallback=None,
            evaluations=evaluations,
            reason="fewer than 2 opt-in peers configured",
        )

    eligible = [ev for ev in evaluations if ev.eligible]
    if not eligible:
        return BurnDecision(
            status="no-usable-peers",
            primary=None,
            fallback=None,
            evaluations=evaluations,
            reason="no eligible usable peers",
        )

    by_id = {ev.peer.id: ev for ev in eligible}
    urgent_sorted = sorted(
        (ev for ev in eligible if ev.urgent),
        key=lambda ev: (
            -ev.urgency,
            -ev.projected_unused_pct,
            ev.resets_at if ev.resets_at is not None else float("inf"),
            peer_index[ev.peer.id],
        ),
    )

    if urgent_sorted:
        candidate = urgent_sorted[0]
        candidate_status = "active"
        candidate_reason = (
            f"{candidate.peer.id} projected {candidate.projected_unused_pct:.0f}% unused "
            f"(urgency {candidate.urgency:.1f})"
        )
    elif burn.home_peer and burn.home_peer in by_id:
        candidate = by_id[burn.home_peer]
        candidate_status = "home"
        candidate_reason = f"no peer above {burn.min_unused_pct:.0f}% projected waste; home default {candidate.peer.id}"
    elif state.active_peer and state.active_peer in by_id:
        candidate = by_id[state.active_peer]
        candidate_status = "home"
        candidate_reason = f"no peer above waste threshold; keeping {candidate.peer.id}"
    else:
        candidate = eligible[0]
        candidate_status = "home"
        candidate_reason = f"no peer above waste threshold; defaulting to {candidate.peer.id}"

    # Finalize primary with anti-flap hysteresis (bypassed immediately if active peer left eligible).
    final_primary = candidate
    status = candidate_status
    reason = candidate_reason
    active_ev = by_id.get(state.active_peer) if state.active_peer else None
    if active_ev is not None and candidate.peer.id != active_ev.peer.id:
        if state.switched_at is not None and (now - state.switched_at) < burn.min_hold_seconds:
            final_primary = active_ev
            status = "held-hysteresis"
            rem = int(burn.min_hold_seconds - (now - state.switched_at))
            reason = f"holding {active_ev.peer.id} ({rem}s left in hold window)"
        elif candidate.urgent and active_ev.urgent and (candidate.urgency - active_ev.urgency) < burn.min_urgency_gain:
            final_primary = active_ev
            status = "held-hysteresis"
            reason = (
                f"holding {active_ev.peer.id} (lead {candidate.urgency - active_ev.urgency:.1f} "
                f"< {burn.min_urgency_gain:.1f})"
            )

    # Select distinct fallback strictly AFTER primary is finalized.
    remaining_urgent = [ev for ev in urgent_sorted if ev.peer.id != final_primary.peer.id]
    remaining_other = [
        ev for ev in eligible if ev.peer.id != final_primary.peer.id and not ev.urgent
    ]
    if remaining_urgent:
        final_fallback: BurnPeer | None = remaining_urgent[0].peer
    elif remaining_other:
        final_fallback = remaining_other[0].peer
    else:
        final_fallback = None

    switched = state.active_peer is not None and final_primary.peer.id != state.active_peer
    return BurnDecision(
        status=status,
        primary=final_primary.peer,
        fallback=final_fallback,
        evaluations=evaluations,
        reason=reason,
        switched=switched,
    )


# ---------------------------------------------------------------------------
# Side-effect-free read-only disk snapshot readers
# ---------------------------------------------------------------------------


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def read_cached_claude_snapshot(backup_root: Path, now: float) -> AccountsSnapshot:
    """Read Claude's roster and UsageStore cache without network or credential access."""
    data = _read_json_dict(Path(backup_root) / "sequence.json")
    accounts_map = data.get("accounts") if data else None
    if not isinstance(accounts_map, dict):
        return AccountsSnapshot(None, (), now)
    active_raw = data.get("activeAccountNumber")
    active = str(active_raw) if active_raw is not None else None
    identities: dict[str, tuple[str, str]] = {}
    for num, info in accounts_map.items():
        if isinstance(info, dict):
            identities[str(num)] = (
                str(info.get("email", "")),
                str(info.get("organizationUuid", "") or ""),
            )
    store = UsageStore(Path(backup_root) / "cache", clock=lambda: now)
    entries = store.entries(identities)
    snaps: list[AccountSnapshot] = []
    for num in sorted(identities, key=lambda n: (len(n), n)):
        info = accounts_map[num]
        if not isinstance(info, dict):
            continue
        snaps.append(
            AccountSnapshot(
                number=num,
                email=str(info.get("email", "")),
                org_name=str(info.get("organizationName", "") or ""),
                org_uuid=str(info.get("organizationUuid", "") or ""),
                is_active=(num == active),
                kind="api_key" if info.get("kind") == "api_key" else "oauth",
                switchable=True,
                usage=entries.get(num, UsageEntry()),
                alias=str(info.get("alias", "") or ""),
                disabled=bool(info.get("disabled")),
                standby=bool(info.get("standby")),
            )
        )
    return AccountsSnapshot(active, tuple(snaps), now)


def read_cached_codex_snapshot(backup_root: Path, now: float) -> AccountsSnapshot:
    """Read Codex's roster and persisted usage files directly via ``codex_usage_store.read_usage``."""
    provider_dir = Path(backup_root) / "codex"
    data = _read_json_dict(provider_dir / "sequence.json")
    accounts_map = data.get("accounts") if data else None
    if not isinstance(accounts_map, dict):
        return AccountsSnapshot(None, (), now)
    active_raw = data.get("activeAccountNumber")
    active = str(active_raw) if active_raw is not None else None
    snaps: list[AccountSnapshot] = []
    for num in sorted(accounts_map, key=lambda n: (len(n), n)):
        info = accounts_map[num]
        if not isinstance(info, dict):
            continue
        entry = read_codex_usage(provider_dir, str(num), info, now)
        snaps.append(
            AccountSnapshot(
                number=str(num),
                email=str(info.get("email", "")),
                org_name=str(info.get("planType", "") or ""),
                org_uuid=str(info.get("accountId", "") or ""),
                is_active=(str(num) == active),
                kind="api_key" if info.get("authMode") == "api_key" else "oauth",
                switchable=True,
                usage=entry,
                disabled=bool(info.get("disabled")),
                standby=bool(info.get("standby")),
            )
        )
    return AccountsSnapshot(active, tuple(snaps), now)


def read_cached_agy_snapshot(backup_root: Path, now: float) -> AccountsSnapshot:
    """Read Antigravity's roster and ``usage-*.json`` files without reconcile/cleanup side effects."""
    from ccswap.agy import AgyAccountSwitcher, AgyError

    agy_dir = Path(backup_root) / "agy"
    data = _read_json_dict(agy_dir / "accounts.json")
    accounts_map = data.get("accounts") if data else None
    if not isinstance(accounts_map, dict):
        return AccountsSnapshot(None, (), now)
    active_raw = data.get("activeAccountNumber")
    active = str(active_raw) if active_raw is not None else None
    snaps: list[AccountSnapshot] = []
    for num in sorted(accounts_map, key=lambda n: (len(n), n)):
        info = accounts_map[num]
        if not isinstance(info, dict):
            continue
        cached = _read_json_dict(agy_dir / f"usage-{num}.json")
        entry = UsageEntry()
        if cached is not None:
            try:
                AgyAccountSwitcher._validate_cache(cached)
            except AgyError:
                cached = None
        if cached is not None:
            fetched = cached.get("fetchedAt")
            raw_rec = cached.get("recovery")
            recovery = UsageRecovery(**raw_rec) if isinstance(raw_rec, dict) else None
            entry = UsageEntry(
                last_good=cached.get("lastGood"),
                fetched_at=fetched if isinstance(fetched, (int, float)) else None,
                age_s=max(0.0, now - fetched) if isinstance(fetched, (int, float)) else None,
                last_attempt_at=cached.get("attemptedAt"),
                last_error=recovery.instruction if recovery is not None else cached.get("error"),
                recovery=recovery,
            )
        snaps.append(
            AccountSnapshot(
                number=str(num),
                email=str(info.get("email", "")),
                org_name="Antigravity",
                org_uuid="",
                is_active=(str(num) == active),
                kind="oauth",
                switchable=(entry.recovery is None),
                usage=entry,
                disabled=bool(info.get("disabled")),
                standby=bool(info.get("standby")),
            )
        )
    return AccountsSnapshot(active, tuple(snaps), now)


def read_cached_snapshots(
    backup_root: Path, providers: Iterable[str], now: float
) -> dict[str, AccountsSnapshot]:
    """Read cached snapshots from disk for the requested provider IDs (zero network/writes)."""
    out: dict[str, AccountsSnapshot] = {}
    for provider in set(providers):
        if provider == "claude":
            out["claude"] = read_cached_claude_snapshot(backup_root, now)
        elif provider == "codex":
            out["codex"] = read_cached_codex_snapshot(backup_root, now)
        elif provider == "agy":
            out["agy"] = read_cached_agy_snapshot(backup_root, now)
    return out
