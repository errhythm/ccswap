"""Directory → account mappings for `cswap run` auto-resolution.

Maps a normalized absolute directory path to a stored account identity
(email + organizationUuid). `cswap run` with no account argument resolves the
current working directory to the nearest mapped ancestor and launches that
account in session mode.

Persisted to ``<backup_dir>/mappings.json``. Identity is stored as the stable
(email, organizationUuid) composite rather than the slot number, since slot
numbers are reused when accounts are removed and re-added. This module is
deliberately decoupled from ``switcher`` (it never imports it): callers resolve
an entry's (email, org) to a live slot via the switcher themselves.
"""

from __future__ import annotations

import json
import os
import sys
import unicodedata
from pathlib import Path

from ccswap.fsutil import atomic_write_text
from ccswap.models import get_timestamp

SCHEMA_VERSION = 1


def normalize_path(p: str | Path) -> str:
    """Normalize a path to a stable, comparable mapping key.

    Expands ``~``, makes the path absolute, resolves symlinks, and applies
    ``os.path.normcase`` (case-folding on Windows, a no-op on POSIX) so the
    same directory produces the same key regardless of how it was typed. The
    exception is macOS, where case and Unicode form stay as typed although the
    file system ignores both; ``_find_key`` matches those.
    """
    resolved = Path(p).expanduser().resolve()
    return os.path.normcase(str(resolved))


def _fold(path: str) -> str:
    """``path`` without the case and Unicode form that macOS ignores."""
    return unicodedata.normalize("NFC", path.casefold())


def _find_key(mappings: dict[str, dict], path: str) -> str | None:
    """The key stored for the normalized ``path``, in whatever spelling.

    A key that differs only in case or Unicode form counts when both name the
    same directory on disk, which they don't on a case-sensitive volume. No
    other key is looked up on disk, so a mapped directory on an unreachable
    volume cannot hold up the lookup of an unrelated one.
    """
    if path in mappings:
        return path
    folded = _fold(path)
    for key in mappings:
        if _fold(key) != folded:
            continue
        try:
            if os.path.samefile(key, path):
                return key
        except OSError:
            continue
    return None


def entry_accounts(entry: dict) -> list[tuple[str, str]]:
    """Ordered (email, org) identities of an entry, old or new format.

    Old files hold one ``email``/``organizationUuid`` pair; new ones add an
    ordered ``accounts`` list (the first-choice pair stays in the top-level
    fields so an older ccswap still reads the file).
    """
    accounts = entry.get("accounts")
    if isinstance(accounts, list) and accounts:
        return [
            (a.get("email", ""), a.get("organizationUuid", "") or "")
            for a in accounts
            if isinstance(a, dict)
        ]
    return [(entry.get("email", ""), entry.get("organizationUuid", "") or "")]


def _entry(accounts: list[tuple[str, str]], added: str | None = None) -> dict:
    entry = {
        "email": accounts[0][0],
        "organizationUuid": accounts[0][1],
        "added": added or get_timestamp(),
    }
    if len(accounts) > 1:
        entry["accounts"] = [
            {"email": e, "organizationUuid": o} for e, o in accounts
        ]
    return entry


class MappingStore:
    """Reads and writes ``<backup_dir>/mappings.json``."""

    def __init__(self, backup_dir: Path):
        self.path = Path(backup_dir) / "mappings.json"

    def load(self) -> dict[str, dict]:
        """Return the normalized-path → entry map (empty on missing/corrupt)."""
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError, OSError):
            return {}
        if not isinstance(data, dict):
            return {}
        mappings = data.get("mappings", {})
        return mappings if isinstance(mappings, dict) else {}

    def all(self) -> dict[str, dict]:
        """Public alias for the full mapping table."""
        return self.load()

    def get(self, path: str | Path) -> dict | None:
        """Exact-match lookup for a normalized path (no ancestor walk)."""
        mappings = self.load()
        key = _find_key(mappings, normalize_path(path))
        return None if key is None else mappings[key]

    def set(self, path: str | Path, email: str, org_uuid: str) -> None:
        """Upsert a single-account mapping for ``path`` and persist atomically."""
        self.set_accounts(path, [(email, org_uuid or "")])

    def set_accounts(self, path: str | Path, accounts: list[tuple[str, str]]) -> None:
        """Upsert an ordered fallback list (duplicates dropped, order kept)."""
        mappings = self.load()
        key = normalize_path(path)
        mappings[_find_key(mappings, key) or key] = _entry(list(dict.fromkeys(accounts)))
        self._write(mappings)

    def remove(self, path: str | Path) -> bool:
        """Delete the mapping for ``path``; return whether one was removed."""
        mappings = self.load()
        key = _find_key(mappings, normalize_path(path))
        if key is None:
            return False
        del mappings[key]
        self._write(mappings)
        return True

    def prune_account(self, email: str, org_uuid: str) -> int:
        """Drop every mapping pointing at (email, org_uuid). Return count removed."""
        mappings = self.load()
        org = org_uuid or ""
        touched = 0
        for key, entry in list(mappings.items()):
            accounts = entry_accounts(entry)
            kept = [a for a in accounts if a != (email, org)]
            if len(kept) == len(accounts):
                continue
            touched += 1
            if kept:
                mappings[key] = _entry(kept, entry.get("added"))
            else:
                del mappings[key]
        if touched:
            self._write(mappings)
        return touched

    def resolve(self, cwd: str | Path) -> tuple[str, dict] | None:
        """Return (key, entry) of the longest mapped ancestor of ``cwd``.

        A mapping matches when its directory equals ``cwd`` or is an ancestor
        of it. The search goes from ``cwd`` up to the root, so nested folders
        inherit the closest mapping.
        """
        mappings = self.load()
        target = Path(normalize_path(cwd))
        for directory in (target, *target.parents):
            key = _find_key(mappings, str(directory))
            if key is not None:
                return key, mappings[key]
        return None

    def _write(self, mappings: dict[str, dict]) -> None:
        """Atomically write the mappings file (temp beside it + rename)."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if sys.platform != "win32":
            os.chmod(self.path.parent, 0o700)
        payload = json.dumps(
            {"schemaVersion": SCHEMA_VERSION, "mappings": mappings}, indent=2
        )
        atomic_write_text(self.path, payload)
