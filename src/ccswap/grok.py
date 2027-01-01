"""Grok CLI file-backed OAuth/API-key accounts and custody."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from ccswap import exit_guard, logging_config, paths
from ccswap.exceptions import ClaudeSwitchError
from ccswap.fsutil import atomic_write_text, stat_stamp
from ccswap.json_output import SCHEMA_VERSION, USAGE_API_KEY, usage_row_fields
from ccswap.locking import FileLock
from ccswap.models import AccountSnapshot, AccountsSnapshot, check_shown, get_timestamp
from ccswap.usage_store import UsageEntry

SWITCH_NOTE = "Grok login changed. Restart running Grok sessions to use it."
_DEFAULT_ORG_LABEL = "Grok"
_SNAPSHOT_IDLE_S = 3600.0
_RENEWAL_LOCK_TIMEOUT_S = 10.0


class GrokError(ClaudeSwitchError):
    """A fixed, secret-free diagnostic for Grok account operations."""


class _NativeUnavailable(GrokError):
    """The live Grok auth file cannot be read safely; saved accounts still can."""


def get_grok_home() -> Path:
    """Return the Grok CLI home directory (``GROK_HOME`` or ``~/.grok``)."""
    env = os.environ.get("GROK_HOME")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".grok"


def get_grok_auth_path(grok_home: Path | None = None) -> Path:
    """Return the path to Grok CLI's ``auth.json``."""
    return (grok_home if grok_home is not None else get_grok_home()) / "auth.json"


def _private_dir(path: Path) -> None:
    missing = []
    current = path
    while not current.exists():
        missing.append(current)
        current = current.parent
    for directory in reversed(missing):
        directory.mkdir(mode=0o700)
    if path.is_symlink() or not path.is_dir():
        raise GrokError("Grok storage directory is unsafe")
    path.chmod(0o700)


def _json_file(path: Path, message: str = "Cannot read valid Grok account data") -> dict:
    try:
        if path.is_symlink():
            raise ValueError
        document = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(document, dict):
            raise ValueError
        return document
    except (OSError, ValueError, UnicodeError):
        raise GrokError(message) from None


def _jwt_claims(token: object) -> dict:
    if not isinstance(token, str) or token.count(".") != 2:
        return {}
    try:
        part = token.split(".")[1]
        raw = base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))
        claims = json.loads(raw.decode("utf-8"))
        return claims if isinstance(claims, dict) else {}
    except (ValueError, UnicodeError):
        return {}


def _parse_expiry(value: object, claims: dict) -> float | None:
    if isinstance(value, str) and value:
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if dt.tzinfo is not None:
                return dt.timestamp()
        except ValueError:
            pass
    exp = claims.get("exp")
    if isinstance(exp, (int, float)) and not isinstance(exp, bool):
        return float(exp)
    return None


def _clean_text(value: object, field_name: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise GrokError(f"Grok auth.json has invalid {field_name}")
    cleaned = value.strip()
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise GrokError(f"Grok auth.json has invalid {field_name}")
    return cleaned


def _entry_rank(item: tuple[str, dict]) -> tuple[int, int, int, str]:
    key, entry = item
    has_email = 0 if isinstance(entry.get("email"), str) and entry["email"].strip() else 1
    has_refresh = 0 if isinstance(entry.get("refresh_token"), str) and entry["refresh_token"] else 1
    xai_issuer = 0 if key.startswith("https://auth.x.ai") else 1
    return (has_email, has_refresh, xai_issuer, key)


@dataclass(frozen=True)
class GrokCredential:
    document: dict
    entry_key: str
    email: str
    user_id: str
    team_id: str
    team_name: str
    auth_mode: str
    expires_at: float | None
    access_token_fp: str | None

    @property
    def has_refresh_token(self) -> bool:
        return bool(self.document[self.entry_key].get("refresh_token"))

    @property
    def kind(self) -> str:
        return "api_key" if self.auth_mode == "api_key" else "oauth"

    @classmethod
    def parse(cls, document: dict) -> GrokCredential:
        if not isinstance(document, dict) or not document:
            raise GrokError("Grok auth.json is empty or invalid")
        candidates = [
            (key, entry)
            for key, entry in document.items()
            if isinstance(key, str)
            and isinstance(entry, dict)
            and isinstance(entry.get("key"), str)
            and entry["key"].strip()
        ]
        if not candidates:
            raise GrokError("Grok auth.json contains no usable login")
        entry_key, entry = min(candidates, key=_entry_rank)
        token = entry["key"].strip()
        claims = _jwt_claims(token)

        raw_mode = entry.get("auth_mode")
        if raw_mode is None:
            auth_mode = "oidc" if entry.get("refresh_token") else "api_key"
        else:
            auth_mode = _clean_text(raw_mode, "auth_mode").lower() or "oidc"

        raw_email = (
            entry.get("email")
            or claims.get("email")
            or claims.get("preferred_username")
            or entry.get("user_id")
            or entry.get("principal_id")
            or claims.get("sub")
        )
        email = _clean_text(raw_email, "email").lower()
        if not email and auth_mode == "api_key":
            # Grok stores no identity with an API key, so label it by a digest of the key.
            digest = hashlib.sha256(token.encode("utf-8")).hexdigest()[:10]
            email = f"api-key-{digest}@grok.local"
        if not email:
            raise GrokError("Grok auth.json has no account email or user ID")

        user_id = _clean_text(
            entry.get("user_id") or entry.get("principal_id") or claims.get("sub") or "",
            "user_id",
        )
        team_id = _clean_text(entry.get("team_id") or claims.get("team_id") or "", "team_id")
        team_name = _clean_text(entry.get("team_name"), "team_name") or _clean_text(
            entry.get("coding_data_team"), "coding_data_team"
        )
        expires_at = _parse_expiry(entry.get("expires_at"), claims)
        return cls(
            document=document,
            entry_key=entry_key,
            email=email,
            user_id=user_id,
            team_id=team_id,
            team_name=team_name,
            auth_mode=auth_mode,
            expires_at=expires_at,
            access_token_fp="sha256-at:" + hashlib.sha256(token.encode("utf-8")).hexdigest(),
        )


def _display_org(team_name: str) -> str:
    if team_name and team_name.lower() != "personal":
        return team_name
    return _DEFAULT_ORG_LABEL


class GrokAccountSwitcher:
    """Manage saved Grok CLI logins backed by ``~/.grok/auth.json``."""

    def __init__(
        self,
        *,
        backup_dir: Path | None = None,
        grok_home: Path | None = None,
        debug: bool = False,
    ) -> None:
        self.backup_dir = backup_dir if backup_dir is not None else paths.get_backup_root() / "grok"
        self.grok_home = grok_home if grok_home is not None else get_grok_home()
        self.auth_file = get_grok_auth_path(self.grok_home)
        self.sequence_file = self.backup_dir / "accounts.json"
        self.debug = debug

    def _lock(self) -> FileLock:
        """The store lock, shared with ``ccswap keeper``, which also writes ``auth.json``."""
        _private_dir(self.backup_dir)
        return FileLock(self.backup_dir.parent / ".lock")

    @contextmanager
    def _renewal_lock(self) -> Iterator[None]:
        """Hold the lock Grok takes while it renews a login.

        A refresh token works only once, so the live login must not be read or
        replaced halfway through a renewal. Grok never deletes this file, so it
        stays here too.
        """
        self.grok_home.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = self.auth_file.with_name(f"{self.auth_file.name}.lock")
        if path.is_symlink():
            raise GrokError("Grok auth.json.lock is a symlink")
        lock = FileLock(path, timeout=_RENEWAL_LOCK_TIMEOUT_S)
        if not lock.acquire():
            raise GrokError("Grok is renewing its login, try again")
        try:
            yield
        finally:
            lock.release()

    def _credential_path(self, number: str) -> Path:
        return self.backup_dir / f"credentials-{number}.json"

    def _write_json(self, path: Path, document: dict) -> None:
        _private_dir(path.parent)
        if path.is_symlink():
            raise GrokError(f"Refusing to write through symlink: {path}")
        atomic_write_text(path, json.dumps(document, indent=2) + "\n")
        try:
            path.chmod(0o600)
        except OSError:
            pass

    def _roster(self) -> dict:
        if not self.sequence_file.exists() and not self.sequence_file.is_symlink():
            return {"schemaVersion": SCHEMA_VERSION, "accounts": {}}
        data = _json_file(self.sequence_file, "Invalid Grok account roster")
        accounts = data.get("accounts")
        if not isinstance(accounts, dict):
            raise GrokError("Invalid Grok account roster")
        for number, meta in accounts.items():
            if not isinstance(number, str) or not number.isdigit() or not isinstance(meta, dict):
                raise GrokError("Invalid Grok account roster")
            if not isinstance(meta.get("email"), str) or not meta["email"].strip():
                raise GrokError("Invalid Grok account roster")
        return {"schemaVersion": SCHEMA_VERSION, "accounts": dict(accounts)}

    def _saved(self, number: str) -> GrokCredential:
        return GrokCredential.parse(
            _json_file(
                self._credential_path(number),
                f"Cannot read saved Grok credentials for account {number}",
            )
        )

    def _native(self) -> GrokCredential | None:
        if not self.auth_file.exists() and not self.auth_file.is_symlink():
            return None
        if self.auth_file.is_symlink():
            raise _NativeUnavailable("Grok auth.json is a symlink")
        try:
            document = _json_file(self.auth_file, "Cannot read Grok auth.json")
            return GrokCredential.parse(document)
        except GrokError as exc:
            raise _NativeUnavailable(str(exc)) from None

    @staticmethod
    def _matching(data: dict, credential: GrokCredential | None) -> str | None:
        if credential is None:
            return None
        teamless = None
        for number in sorted(data["accounts"], key=int):
            meta = data["accounts"][number]
            slot_uid = (meta.get("userId") or "").strip()
            slot_tid = (meta.get("teamId") or "").strip()
            if credential.user_id and slot_uid:
                if slot_uid == credential.user_id:
                    if slot_tid == credential.team_id:
                        return number
                    if not slot_tid and teamless is None:
                        # Grok fills in the team a moment after a device-code sign-in.
                        teamless = number
            elif meta["email"].strip().lower() == credential.email and slot_tid == credential.team_id:
                return number
        return teamless

    def _would_drop_refresh_token(self, number: str, live: GrokCredential) -> bool:
        if live.has_refresh_token:
            return False
        try:
            return self._saved(number).has_refresh_token
        except GrokError:
            return False

    def _capture(self, data: dict, credential: GrokCredential) -> str:
        number = self._matching(data, credential)
        if number is not None and self._would_drop_refresh_token(number, credential):
            return number  # A login borrowed from the keeper; the saved one is complete.
        if number is None:
            next_num = max((int(n) for n in data["accounts"]), default=0) + 1
            number = str(next_num)
            added = get_timestamp()
        else:
            added = data["accounts"][number].get("added") or get_timestamp()
        self._write_json(self._credential_path(number), credential.document)
        data["accounts"][number] = {
            "email": credential.email,
            "userId": credential.user_id,
            "teamId": credential.team_id,
            "teamName": credential.team_name,
            "authMode": credential.auth_mode,
            "added": added,
        }
        self._write_json(self.sequence_file, data)
        return number

    @staticmethod
    def _resolve(identifier: str, data: dict) -> str:
        if identifier in data["accounts"]:
            return identifier
        needle = identifier.strip().lower()
        matches = [
            number
            for number, meta in data["accounts"].items()
            if meta["email"].strip().lower() == needle
        ]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise GrokError(
                f"Multiple Grok accounts match '{identifier}'; use a slot number instead"
            )
        raise GrokError(f"No saved Grok account matches '{identifier}'")

    @exit_guard.must_finish
    def _activate(self, target: GrokCredential) -> None:
        if self.auth_file.is_symlink():
            raise GrokError("Grok auth.json is a symlink")
        self.auth_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        atomic_write_text(self.auth_file, json.dumps(target.document, indent=2) + "\n")
        try:
            self.auth_file.chmod(0o600)
        except OSError:
            pass
        observed = self._native()
        if observed is None or observed.document != target.document:
            raise GrokError("Grok login write could not be verified")

    def add_account(self) -> None:
        with self._lock():
            data = self._roster()
            if not self.auth_file.exists() and not self.auth_file.is_symlink():
                raise GrokError("No Grok login found; sign in with 'grok login' first")
            with self._renewal_lock():
                login = self._native()
                if login is None:
                    raise GrokError("No Grok login found; sign in with 'grok login' first")
                existing = self._matching(data, login)
                kept = existing is not None and self._would_drop_refresh_token(existing, login)
                number = self._capture(data, login)
        if kept:
            print("Kept the saved Grok login with its refresh token")
            return
        print(f"Saved Grok account {number}: {login.email}")

    def switch_to(self, identifier: str, json_output: bool = False) -> dict:
        with self._lock():
            data = self._roster()
            number = self._resolve(identifier, data)
            target = self._saved(number)
            with self._renewal_lock():
                original = self._native()
                previous = self._matching(data, original)
                source = previous
                if original is not None:
                    source = self._capture(data, original)
                    if previous == number:
                        target = original
                self._activate(target)
        if source != number:
            logging_config.log_switch(self.backup_dir.parent, "grok", source, number)
        payload = {
            "provider": "grok",
            "switched": True,
            "from": {
                "number": int(previous) if previous else None,
                "email": original.email if original else None,
            },
            "to": {"number": int(number), "email": target.email},
            "reason": "requested",
            "note": SWITCH_NOTE,
        }
        if not json_output:
            print(f"Switched Grok to account {number}: {target.email}")
            print(SWITCH_NOTE)
        return payload

    def remove_account(
        self, identifier: str, assume_yes: bool = False, shown: dict | None = None
    ) -> None:
        with self._lock():
            data = self._roster()
            number = self._resolve(identifier, data)
            meta = data["accounts"][number]
            check_shown(shown, number, meta["email"], meta.get("teamId") or "")
            if (
                not assume_yes
                and input(f"Remove saved Grok account {number} ({meta['email']})? [y/N] ").lower() != "y"
            ):
                return
            data["accounts"].pop(number)
            self._write_json(self.sequence_file, data)
            self._credential_path(number).unlink(missing_ok=True)
        print(f"Removed saved Grok account {number}")

    def _build_snapshot(
        self, data: dict, active: str | None, native_login: GrokCredential | None
    ) -> AccountsSnapshot:
        accounts: list[AccountSnapshot] = []
        for number in sorted(data["accounts"], key=int):
            meta = data["accounts"][number]
            auth_mode = (meta.get("authMode") or "oidc").lower()
            kind = "api_key" if auth_mode == "api_key" else "oauth"
            fp: str | None = None
            if number == active and native_login is not None:
                fp = native_login.access_token_fp
            else:
                try:
                    fp = self._saved(number).access_token_fp
                except GrokError:
                    fp = None
            entry = UsageEntry(sentinel=USAGE_API_KEY if kind == "api_key" else None)
            accounts.append(
                AccountSnapshot(
                    number=number,
                    email=meta["email"],
                    org_name=_display_org(meta.get("teamName") or ""),
                    org_uuid=meta.get("teamId") or "",
                    is_active=number == active,
                    kind=kind,
                    switchable=True,
                    usage=entry,
                    account_uuid=meta.get("userId") or "",
                    access_token_fp=fp,
                )
            )
        return AccountsSnapshot(active, tuple(accounts), time.time())

    def accounts_snapshot(self, fetch: set[str] | None = None) -> AccountsSnapshot:
        del fetch  # Grok CLI has no non-interactive plan usage endpoint yet.
        if not self.sequence_file.exists() and not self.sequence_file.is_symlink():
            return AccountsSnapshot(None, (), time.time())
        with self._lock():
            data = self._roster()
            login = self._native() if data["accounts"] else None
            active = self._matching(data, login)
            return self._build_snapshot(data, active, login)

    def _cached_snapshot(self) -> AccountsSnapshot:
        if not self.sequence_file.exists() and not self.sequence_file.is_symlink():
            return AccountsSnapshot(None, (), time.time())
        with self._lock():
            return self._build_snapshot(self._roster(), None, None)

    def snapshot_stamp(self) -> tuple:
        """Change token for the files :meth:`accounts_snapshot` reads."""
        roster = stat_stamp([self.sequence_file])
        try:
            saved = sorted(
                p for p in self.backup_dir.iterdir() if p.name.startswith("credentials-") and p.suffix == ".json"
            )
        except OSError:
            saved = []
        return roster, stat_stamp([self.auth_file, *saved])

    def snapshot_due_at(self, snapshot: AccountsSnapshot, *, store_only: bool = False) -> float:
        del store_only
        return snapshot.taken_at + _SNAPSHOT_IDLE_S

    def list_payload(self, sort: str | None = None) -> dict:
        del sort  # No usage reset windows yet.
        error = None
        try:
            snapshot = self.accounts_snapshot()
        except _NativeUnavailable as exc:
            snapshot, error = self._cached_snapshot(), str(exc)
        roster = self._roster()["accounts"] if snapshot.accounts else {}
        return {
            "schemaVersion": SCHEMA_VERSION,
            "provider": "grok",
            "activeAccountNumber": int(snapshot.active_number) if snapshot.active_number else None,
            "accounts": [
                {
                    "number": int(account.number),
                    "email": account.email,
                    "authMode": (roster.get(account.number) or {}).get("authMode") or account.kind,
                    "active": account.is_active,
                    **(
                        {"teamId": account.org_uuid}
                        if account.org_uuid
                        else {}
                    ),
                    **(
                        {"teamName": account.org_name}
                        if account.org_name != _DEFAULT_ORG_LABEL
                        else {}
                    ),
                    **usage_row_fields(account.usage.decision_value()),
                    "error": account.usage.last_error,
                }
                for account in snapshot.accounts
            ],
            **({"error": error} if error else {}),
        }

    def list_accounts(self, json_output: bool = False, sort: str | None = None) -> dict:
        payload = self.list_payload(sort)
        if json_output:
            print(json.dumps(payload, indent=2))
            return payload
        if payload.get("error"):
            print(
                f"{payload['error']}. Showing saved accounts; switching stays blocked until this is fixed."
            )
        if not payload["accounts"]:
            print("No managed Grok accounts")
        else:
            for account in payload["accounts"]:
                marker = " ● active" if account["active"] else ""
                tag = account.get("teamName") or _DEFAULT_ORG_LABEL
                print(f"{account['number']:>2}  {account['email']}  [{tag}]{marker}")
        return payload

    def status(self, json_output: bool = False) -> dict:
        payload_list = self.list_payload()
        active = next((account for account in payload_list["accounts"] if account["active"]), None)
        payload = {
            "provider": "grok",
            "activeAccountNumber": payload_list["activeAccountNumber"],
            "email": active["email"] if active else None,
            **({"error": payload_list["error"]} if payload_list.get("error") else {}),
        }
        if json_output:
            print(json.dumps(payload, indent=2))
        else:
            if payload.get("error"):
                print(payload["error"])
            elif active:
                print(f"Active Grok: {active['email']}")
            else:
                print("No managed Grok account is active")
        return payload
