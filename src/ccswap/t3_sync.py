"""Safe atomic sync of T3 Code's ``settings.json`` default and fallback models.

Uses ``fsutil.atomic_write_text`` directly (never ``settings.atomic_write_json``,
which unconditionally chmods the parent directory to ``0o700``), mirrors T3
Code's ``providerInstances`` enablement rules and ``ModelSelection`` option
validation, detects manual overrides with cooldown, and retries on concurrent
T3 writes before publishing.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ccswap.burn import BurnDecision, evaluate_burn
from ccswap.burn_state import BurnState
from ccswap.exceptions import ConfigError
from ccswap.fsutil import atomic_write_text, publish_target
from ccswap.models import AccountsSnapshot
from ccswap.settings import AutoSwitchSettings, BurnPeer, BurnSettings

_logger = logging.getLogger("ccswap")

PROVIDER_TO_T3_DRIVER: dict[str, str] = {
    "claude": "claudeAgent",
    "codex": "codex",
    "agy": "antigravity",
}

# Mirrors t3code/packages/contracts/src/settings.ts: codex and claudeAgent are
# enabled by default when absent from providerInstances; antigravity is in
# DEFAULT_DISABLED_PROVIDER_DRIVERS and must be explicitly enabled.
DEFAULT_ENABLED_T3_INSTANCES: dict[str, str] = {
    "claudeAgent": "claudeAgent",
    "codex": "codex",
}

MAX_CONFLICT_RETRIES = 2


@dataclass(frozen=True)
class T3SyncResult:
    """Result of one T3 Code settings evaluation and sync pass."""

    status: str  # "synced" | "no-op" | "dry-run" | "paused-manual-override" | "disabled" | "no-usable-peers" | "missing-t3-settings" | "invalid-t3-settings" | "conflict-skipped" | "write-failed"
    decision: BurnDecision
    next_state: BurnState
    wrote: bool = False
    diagnostic: str | None = None
    planned_default: dict[str, Any] | None = None
    planned_fallback: dict[str, Any] | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "wrote": self.wrote,
            "diagnostic": self.diagnostic,
            "plannedDefault": self.planned_default,
            "plannedFallback": self.planned_fallback,
            "decision": self.decision.to_json(),
        }


def default_t3_settings_path() -> Path:
    return Path.home() / ".t3" / "userdata" / "settings.json"


def resolve_t3_settings_path(configured: str | None) -> Path:
    if configured and configured.strip():
        return Path(configured.strip()).expanduser()
    return default_t3_settings_path()


def _validate_peer_selection_fields(peer: BurnPeer) -> tuple[bool, str | None]:
    if not isinstance(peer.instance_id, str) or not peer.instance_id.strip():
        return (False, "empty-instance-id")
    if not isinstance(peer.model, str) or not peer.model.strip():
        return (False, "empty-model")
    for opt_id, opt_val in peer.options:
        if not isinstance(opt_id, str) or not opt_id.strip():
            return (False, "invalid-option-id")
        if isinstance(opt_val, bool):
            continue
        if isinstance(opt_val, str) and opt_val.strip():
            continue
        return (False, f"invalid-option-value:{opt_id}")
    return (True, None)


def validate_t3_instance(t3_data: Mapping[str, Any], peer: BurnPeer) -> tuple[bool, str | None]:
    """Check whether ``peer`` is a valid, enabled T3 Code target in ``t3_data``."""
    ok, err = _validate_peer_selection_fields(peer)
    if not ok:
        return (False, err)

    expected_driver = PROVIDER_TO_T3_DRIVER.get(peer.provider)
    if expected_driver is None:
        return (False, f"unsupported-provider:{peer.provider}")

    instances = t3_data.get("providerInstances")
    if isinstance(instances, dict) and peer.instance_id in instances:
        entry = instances[peer.instance_id]
        if not isinstance(entry, dict):
            return (False, f"invalid-instance:{peer.instance_id}")
        if entry.get("enabled") is False:
            return (False, f"instance-disabled:{peer.instance_id}")
        cfg = entry.get("config")
        if isinstance(cfg, dict) and cfg.get("enabled") is False:
            return (False, f"instance-disabled:{peer.instance_id}")
        driver = entry.get("driver")
        if isinstance(driver, str) and driver.strip() and driver.strip() != expected_driver:
            return (False, f"driver-mismatch:{driver.strip()}!={expected_driver}")
        return (True, None)

    if DEFAULT_ENABLED_T3_INSTANCES.get(peer.instance_id) == expected_driver:
        return (True, None)
    return (False, f"instance-not-enabled:{peer.instance_id}")


def peer_to_model_selection(peer: BurnPeer) -> dict[str, Any]:
    """Serialize ``peer`` into T3 Code's ``ModelSelection`` JSON object."""
    ok, err = _validate_peer_selection_fields(peer)
    if not ok:
        raise ConfigError(f"invalid T3 model selection for peer {peer.id!r}: {err}")
    return {
        "instanceId": peer.instance_id.strip(),
        "model": peer.model.strip(),
        "options": [{"id": k.strip(), "value": v} for k, v in peer.options],
    }


def _canonical_selection(value: Any) -> tuple[str, str, tuple[tuple[str, str | bool], ...]] | None:
    """Canonical comparable key for a T3 ``ModelSelection`` or ``None``."""
    if not isinstance(value, dict):
        return None
    inst = value.get("instanceId")
    model = value.get("model")
    if not isinstance(inst, str) or not isinstance(model, str):
        return None
    raw_opts = value.get("options")
    opts: list[tuple[str, str | bool]] = []
    if isinstance(raw_opts, list):
        for item in raw_opts:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                v = item.get("value")
                if isinstance(v, (str, bool)):
                    opts.append((item["id"], v))
    return (inst, model, tuple(opts))


def _same_selection(left: Any, right: Any) -> bool:
    if left is None and right is None:
        return True
    if left is None or right is None:
        return False
    c_left = _canonical_selection(left)
    c_right = _canonical_selection(right)
    if c_left is not None and c_right is not None:
        return c_left == c_right
    return left == right


def _file_fingerprint(resolved: Path) -> tuple[tuple[int, int, int, int], int, str]:
    st = os.stat(resolved)
    text = resolved.read_text(encoding="utf-8")
    return ((st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size), st.st_mode & 0o777, text)


def sync_t3_settings(
    t3_path: Path,
    burn: BurnSettings,
    auto: AutoSwitchSettings,
    snapshots: Mapping[str, AccountsSnapshot | None],
    state: BurnState,
    now: float,
    *,
    dry_run: bool = False,
    max_retries: int = MAX_CONFLICT_RETRIES,
) -> T3SyncResult:
    """Evaluate burn peers against T3 Code's ``settings.json`` and sync atomically."""
    resolved = publish_target(t3_path)
    attempts = max(1, max_retries + 1)

    for attempt in range(attempts):
        try:
            fp_before, file_mode, raw_text = _file_fingerprint(resolved)
        except FileNotFoundError:
            decision = evaluate_burn(burn, auto, snapshots, state, now)
            diag = f"T3 settings file not found: {t3_path}"
            _logger.warning("burn sync: %s", diag)
            return T3SyncResult(
                status="missing-t3-settings",
                decision=decision,
                next_state=replace(state, last_diagnostic=diag),
                wrote=False,
                diagnostic=diag,
            )
        except (OSError, UnicodeDecodeError) as exc:
            decision = evaluate_burn(burn, auto, snapshots, state, now)
            diag = f"could not read T3 settings {t3_path}: {exc}"
            _logger.warning("burn sync: %s", diag)
            return T3SyncResult(
                status="invalid-t3-settings",
                decision=decision,
                next_state=replace(state, last_diagnostic=diag),
                wrote=False,
                diagnostic=diag,
            )

        try:
            t3_data = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            decision = evaluate_burn(burn, auto, snapshots, state, now)
            diag = f"malformed JSON in T3 settings {t3_path}: {exc}"
            _logger.warning("burn sync: %s", diag)
            return T3SyncResult(
                status="invalid-t3-settings",
                decision=decision,
                next_state=replace(state, last_diagnostic=diag),
                wrote=False,
                diagnostic=diag,
            )

        if not isinstance(t3_data, dict):
            decision = evaluate_burn(burn, auto, snapshots, state, now)
            diag = f"T3 settings {t3_path} is not a JSON object"
            _logger.warning("burn sync: %s", diag)
            return T3SyncResult(
                status="invalid-t3-settings",
                decision=decision,
                next_state=replace(state, last_diagnostic=diag),
                wrote=False,
                diagnostic=diag,
            )

        t3_eligibility = {
            peer.id: validate_t3_instance(t3_data, peer) for peer in burn.peers
        }
        decision = evaluate_burn(
            burn, auto, snapshots, state, now, t3_eligibility=t3_eligibility
        )

        if decision.status == "disabled":
            return T3SyncResult(
                status="disabled",
                decision=decision,
                next_state=state,
                wrote=False,
                diagnostic=decision.reason,
            )

        # Check manual override on EVERY enabled sync tick (even if primary did not change).
        current_default = t3_data.get("defaultModelSelection")
        if state.last_written_default is not None and not _same_selection(
            current_default, state.last_written_default
        ):
            same_observed = (
                state.manual_override_observed_set
                and _same_selection(current_default, state.manual_override_observed)
            )
            if not same_observed:
                override_until = now + burn.manual_override_cooldown_seconds
                observed_value = current_default if isinstance(current_default, dict) else None
                override_state = replace(
                    state,
                    manual_override_observed_set=True,
                    manual_override_observed=observed_value,
                    manual_override_until=override_until,
                    last_diagnostic="paused after manual T3 defaultModelSelection change",
                )
            else:
                override_until = state.manual_override_until
                override_state = state

            if override_until is not None and now < override_until:
                rem = max(1, int(override_until - now))
                return T3SyncResult(
                    status="paused-manual-override",
                    decision=decision,
                    next_state=override_state,
                    wrote=False,
                    diagnostic=f"manual T3 override active ({rem}s remaining)",
                )

        if decision.primary is None:
            return T3SyncResult(
                status=decision.status,
                decision=decision,
                next_state=replace(state, last_diagnostic=decision.reason),
                wrote=False,
                diagnostic=decision.reason,
            )

        try:
            desired_default = peer_to_model_selection(decision.primary)
            desired_fallback = (
                peer_to_model_selection(decision.fallback)
                if decision.fallback is not None
                else None
            )
        except ConfigError as exc:
            diag = str(exc)
            _logger.warning("burn sync: %s", diag)
            return T3SyncResult(
                status="invalid-t3-settings",
                decision=decision,
                next_state=replace(state, last_diagnostic=diag),
                wrote=False,
                diagnostic=diag,
            )

        default_matches = _same_selection(current_default, desired_default)
        fallback_matches = _same_selection(
            t3_data.get("fallbackModelSelection"), desired_fallback
        )
        if default_matches and fallback_matches:
            switched_at = (
                now
                if (state.active_peer != decision.primary.id or state.switched_at is None)
                else state.switched_at
            )
            reconciled_state = BurnState(
                active_peer=decision.primary.id,
                switched_at=switched_at,
                last_written_default=desired_default,
                last_written_fallback_set=True,
                last_written_fallback=desired_fallback,
                manual_override_until=None,
                manual_override_observed_set=False,
                manual_override_observed=None,
                last_diagnostic=None,
            )
            return T3SyncResult(
                status="no-op",
                decision=decision,
                next_state=reconciled_state,
                wrote=False,
                planned_default=desired_default,
                planned_fallback=desired_fallback,
            )

        if dry_run:
            return T3SyncResult(
                status="dry-run",
                decision=decision,
                next_state=state,
                wrote=False,
                planned_default=desired_default,
                planned_fallback=desired_fallback,
            )

        # Patch only top-level defaultModelSelection and fallbackModelSelection.
        t3_data["defaultModelSelection"] = desired_default
        t3_data["fallbackModelSelection"] = desired_fallback
        serialized = json.dumps(t3_data, indent=2, ensure_ascii=False) + "\n"

        # Re-stat and verify content unchanged immediately before publishing.
        try:
            fp_check, _, text_check = _file_fingerprint(resolved)
        except OSError:
            fp_check, text_check = None, None
        if fp_check != fp_before or text_check != raw_text:
            if attempt + 1 < attempts:
                continue
            diag = f"concurrent modification detected on {t3_path}; skipped write"
            _logger.warning("burn sync: %s", diag)
            return T3SyncResult(
                status="conflict-skipped",
                decision=decision,
                next_state=replace(state, last_diagnostic=diag),
                wrote=False,
                diagnostic=diag,
                planned_default=desired_default,
                planned_fallback=desired_fallback,
            )

        try:
            atomic_write_text(t3_path, serialized, mode=file_mode or 0o644)
        except OSError as exc:
            diag = f"failed writing T3 settings {t3_path}: {exc}"
            _logger.warning("burn sync: %s", diag)
            return T3SyncResult(
                status="write-failed",
                decision=decision,
                next_state=replace(state, last_diagnostic=diag),
                wrote=False,
                diagnostic=diag,
                planned_default=desired_default,
                planned_fallback=desired_fallback,
            )

        switched_at = (
            now
            if (state.active_peer != decision.primary.id or state.switched_at is None)
            else state.switched_at
        )
        committed_state = BurnState(
            active_peer=decision.primary.id,
            switched_at=switched_at,
            last_written_default=desired_default,
            last_written_fallback_set=True,
            last_written_fallback=desired_fallback,
            manual_override_until=None,
            manual_override_observed_set=False,
            manual_override_observed=None,
            last_diagnostic=None,
        )
        return T3SyncResult(
            status="synced",
            decision=decision,
            next_state=committed_state,
            wrote=True,
            planned_default=desired_default,
            planned_fallback=desired_fallback,
        )

    # Unreachable due to loop return, kept for type checkers.
    return T3SyncResult(
        status="conflict-skipped",
        decision=evaluate_burn(burn, auto, snapshots, state, now),
        next_state=state,
        wrote=False,
    )
