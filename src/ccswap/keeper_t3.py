"""Keep T3 Code favorite models the same on every machine.

The keeper stores one list of ``{"provider", "model"}`` entries. A machine
sends its current favorites alongside the list both sides last agreed on, so
starring a model on one machine and starring another on a second machine merge
cleanly without conflicts, and an offline machine catches up on its next sync
without undoing newer changes.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

from ccswap.exceptions import ClaudeSwitchError
from ccswap.fsutil import atomic_write_text, publish_target
from ccswap.keeper import KeeperError, call_keeper, client_config, client_lock, keeper_root, save_client
from ccswap.locking import FileLock
from ccswap.t3_sync import default_t3_settings_path

_MAX_FAVORITES = 500
_MAX_FIELD_LEN = 256


def _key(entry: dict[str, str]) -> tuple[str, str]:
    return (entry["provider"], entry["model"])


def _normalize(raw: object) -> list[dict[str, str]]:
    if not isinstance(raw, list):
        raise KeeperError("favorites must be a list")
    if len(raw) > _MAX_FAVORITES:
        raise KeeperError(f"too many favorites (limit {_MAX_FAVORITES})")
    seen: set[tuple[str, str]] = set()
    entries: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise KeeperError("each favorite must be an object with provider and model")
        provider = item.get("provider")
        model = item.get("model")
        if (
            not isinstance(provider, str)
            or not isinstance(model, str)
            or not provider.strip()
            or not model.strip()
            or len(provider) > _MAX_FIELD_LEN
            or len(model) > _MAX_FIELD_LEN
        ):
            raise KeeperError("each favorite needs non-empty provider and model strings")
        entry = {"provider": provider, "model": model}
        key = _key(entry)
        if key not in seen:
            seen.add(key)
            entries.append(entry)
    return entries


def _normalize_optional(raw: object) -> list[dict[str, str]] | None:
    return None if raw is None else _normalize(raw)


def _stored_path() -> Path:
    return keeper_root() / "t3-favorites.json"


def _read_stored(path: Path) -> list[dict[str, str]] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise KeeperError(f"{path} is not readable JSON") from exc
    return _normalize(raw)


def _merge(
    kept: list[dict[str, str]] | None,
    theirs: list[dict[str, str]] | None,
    base: list[dict[str, str]] | None,
    *,
    force: bool = False,
    take_keeper: bool = False,
) -> list[dict[str, str]] | None:
    if kept is None:
        return theirs
    if take_keeper:
        return kept
    if force and theirs is not None:
        return theirs
    if theirs is None:
        return kept
    if base is None:
        # First sync for this machine: union both sides so nothing is dropped.
        kept_keys = {_key(entry) for entry in kept}
        return kept + [entry for entry in theirs if _key(entry) not in kept_keys]
    base_keys = {_key(entry) for entry in base}
    theirs_keys = {_key(entry) for entry in theirs}
    removed = base_keys - theirs_keys
    added = [entry for entry in theirs if _key(entry) not in base_keys]
    remaining = [entry for entry in kept if _key(entry) not in removed]
    remaining_keys = {_key(entry) for entry in remaining}
    return remaining + [entry for entry in added if _key(entry) not in remaining_keys]


def exchange(request: object) -> dict[str, Any]:
    """The keeper's side: merge a client's T3 favorites and answer with the kept list."""
    if not isinstance(request, dict):
        raise KeeperError("the request was not a favorites payload")
    theirs = _normalize_optional(request.get("favorites"))
    base = _normalize_optional(request.get("base"))
    force = bool(request.get("force"))
    take_keeper = bool(request.get("take_keeper"))

    keeper_root().mkdir(mode=0o700, parents=True, exist_ok=True)
    stored_at = _stored_path()
    with FileLock(keeper_root() / ".t3-favorites.lock", timeout=30):
        kept = _read_stored(stored_at)
        merged = _merge(kept, theirs, base, force=force, take_keeper=take_keeper)
        if merged is not None and merged != kept:
            if kept is not None:
                atomic_write_text(
                    stored_at.with_name(stored_at.name + ".previous"),
                    json.dumps(kept, indent=2, ensure_ascii=False) + "\n",
                )
            atomic_write_text(stored_at, json.dumps(merged, indent=2, ensure_ascii=False) + "\n")
    return {"favorites": merged}


def _read_t3_settings(path: Path) -> tuple[Path, str, dict[str, Any], int]:
    resolved = publish_target(path)
    try:
        st = os.stat(resolved)
        raw_text = resolved.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise KeeperError(f"T3 settings file not found: {path}") from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise KeeperError(f"{path} is not readable text") from exc
    try:
        data = json.loads(raw_text)
    except ValueError as exc:
        raise KeeperError(f"{path} is not valid JSON") from exc
    if not isinstance(data, dict):
        raise KeeperError(f"{path} is not a JSON object")
    return resolved, raw_text, data, stat.S_IMODE(st.st_mode)


def _write_t3_favorites(
    path: Path,
    resolved: Path,
    before_text: str,
    data: dict[str, Any],
    mode: int,
    favorites: list[dict[str, str]],
) -> None:
    try:
        current_text = resolved.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise KeeperError(f"{path} could not be verified before writing") from exc
    if current_text != before_text:
        raise KeeperError("T3 settings changed during the sync; run it again")
    updated = dict(data)
    updated["favorites"] = favorites
    serialized = json.dumps(updated, indent=2, ensure_ascii=False) + "\n"
    atomic_write_text(path, serialized, mode=mode or 0o600)


def _count_label(count: int) -> str:
    return "1 model" if count == 1 else f"{count} models"


def sync_t3_favorites(
    use: str | None = None,
    *,
    t3_path: Path | None = None,
) -> tuple[list[str], list[str]]:
    """Exchange T3 Code favorite models with the keeper."""
    done: list[str] = []
    problems: list[str] = []
    with client_lock():
        config = client_config() or {}
        if "t3_favorites" not in config:
            return done, problems
        path = t3_path or default_t3_settings_path()
        try:
            resolved, before_text, data, mode = _read_t3_settings(path)
            raw_local = data.get("favorites")
            local_favs = _normalize(raw_local) if raw_local is not None else []
        except ClaudeSwitchError as exc:
            problems.append(f"t3 favorites: {exc}")
            return done, problems

        base = config.get("t3_favorites")
        request = {
            "favorites": local_favs,
            "base": base,
            "force": use == "mine",
            "take_keeper": use in ("theirs", "keeper"),
        }
        try:
            if config["host"] == "local":
                answer = exchange(request)
            else:
                answer = call_keeper(config["host"], ["exchange-t3-favorites"], json.dumps(request))
            got = _normalize_optional(answer.get("favorites"))
        except ClaudeSwitchError as exc:
            problems.append(f"t3 favorites: {exc}")
            return done, problems

        if got is None:
            return done, problems

        if got != local_favs or raw_local is None:
            try:
                _write_t3_favorites(path, resolved, before_text, data, mode, got)
            except (ClaudeSwitchError, OSError) as exc:
                problems.append(f"t3 favorites: {exc}")
                return done, problems
            done.append(f"t3 favorites: updated from the keeper ({_count_label(len(got))})")
        elif base != got:
            done.append(f"t3 favorites: shared with the keeper ({_count_label(len(got))})")

        config["t3_favorites"] = got
        save_client(config)
    return done, problems
