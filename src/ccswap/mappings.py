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
from pathlib import Path

from ccswap.fsutil import atomic_write_text
from ccswap.models import get_timestamp

SCHEMA_VERSION = 1


def normalize_path(p: str | Path) -> str:
    """Normalize a path to a stable, comparable mapping key.

    Expands ``~``, makes the path absolute, resolves symlinks, and applies
    ``os.path.normcase`` (case-folding on Windows, a no-op on POSIX) so the
    same directory always produces the same key regardless of how it was typed.
    """
    resolved = Path(p).expanduser().resolve()
    return os.path.normcase(str(resolved))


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
        return self.load().get(normalize_path(path))

    def set(self, path: str | Path, email: str, org_uuid: str) -> None:
        """Upsert a single-account mapping for ``path`` and persist atomically."""
        self.set_accounts(path, [(email, org_uuid or "")])

    def set_accounts(self, path: str | Path, accounts: list[tuple[str, str]]) -> None:
        """Upsert an ordered fallback list (duplicates dropped, order kept)."""
        mappings = self.load()
        mappings[normalize_path(path)] = _entry(list(dict.fromkeys(accounts)))
        self._write(mappings)

    def add(self, path: str | Path, email: str, org_uuid: str) -> None:
        """Append an account to ``path``'s list (creates it; no duplicates)."""
        existing = self.get(path)
        current = entry_accounts(existing) if existing else []
        self.set_accounts(path, current + [(email, org_uuid or "")])

    def remove(self, path: str | Path) -> bool:
        """Delete the mapping for ``path``; return whether one was removed."""
        mappings = self.load()
        if mappings.pop(normalize_path(path), None) is None:
            return False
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
        of it. The most specific (longest path) match wins, so nested folders
        inherit the closest mapping. All candidates lie on the single
        root→cwd chain, so the longest key string is the deepest match.
        """
        target = Path(normalize_path(cwd))
        best: tuple[str, dict] | None = None
        best_len = -1
        for key, entry in self.load().items():
            candidate = Path(key)
            if candidate == target or candidate in target.parents:
                if len(key) > best_len:
                    best = (key, entry)
                    best_len = len(key)
        return best

    def _write(self, mappings: dict[str, dict]) -> None:
        """Atomically write the mappings file (temp beside it + rename)."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if sys.platform != "win32":
            os.chmod(self.path.parent, 0o700)
        payload = json.dumps(
            {"schemaVersion": SCHEMA_VERSION, "mappings": mappings}, indent=2
        )
        atomic_write_text(self.path, payload)
