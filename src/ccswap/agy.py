"""Antigravity personal OAuth accounts, native custody, and scoped quotas."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from collections.abc import Callable
from pathlib import Path

from ccswap import exit_guard, macos_keychain, paths, spawn, usage_history
from ccswap.settings import load_ui_settings
from ccswap.exceptions import ClaudeSwitchError, LockError
from ccswap.fsutil import atomic_write_text, stat_stamp
from ccswap.json_output import SCHEMA_VERSION, usage_row_fields
from ccswap.locking import FileLock
from ccswap.models import AccountSnapshot, AccountsSnapshot, check_shown
from ccswap.usage_store import UsageEntry, UsageRecovery

_SERVICE = "gemini"
_ACCOUNT = "antigravity"
# agy 1.5.30+ keeps the live login under this account and leaves the old one
# behind, possibly stale; it still reads the old one when the new one is absent.
_ACCOUNT_UNIFIED = "antigravity-unified"
_AUTH_METHOD = "consumer"
_RELATIVE_AUTH = Path(".gemini/antigravity-cli/antigravity-oauth-token")
# Env names agy reads, checked with `strings` against agy 1.5.25: GEMINI_HOME
# moves its state root, and AGY_CLI_FORCE_FILE_TOKEN_STORAGE keeps the token in
# a file instead of the Keychain. Only names the binary carries belong here;
# test_agy_staged_env_names_exist_in_installed_agy checks a local agy.
_STAGED_AGY_ENV = {"AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "1"}
_SSH_KEYS = ("SSH_TTY", "SSH_CLIENT", "SSH_CONNECTION")
_USAGE_TIMEOUT = 45
_USAGE_PROMPT = "/usage"
_NO_USAGE_SUBCOMMAND = 'unexpected argument "usage"'
_POLL_SECONDS = 60
_ORPHAN_TEMPDIR_GRACE_S = 120.0
_LAUNCH_LEASE_LOCK_TIMEOUT_S = 15.0
# Staging waits for the account lock while holding the stage lock, and a usage
# poll can hold the account lock for _USAGE_TIMEOUT + 10 seconds. A parallel
# launch of the same stage must outwait that, plus a margin for staging itself.
_STAGE_LOCK_TIMEOUT_S = float(_USAGE_TIMEOUT + 10 + 15)
_CLI_MISSING = (
    "Antigravity CLI is not installed. Install it from "
    "https://antigravity.google/docs/getting-started/"
)
SWITCH_NOTE = "Shared Antigravity login changed. Restart existing CLI, App, or IDE sessions to use it."
_USAGE_ERRORS = (
    _CLI_MISSING,
    "Antigravity CLI is not installed",
    "Antigravity usage command failed",
    "Antigravity usage command failed or timed out",
    "Antigravity returned invalid quota JSON",
    "Antigravity returned invalid or unavailable quota data",
    "Antigravity usage unavailable",
)


class AgyError(ClaudeSwitchError):
    """A fixed, secret-free diagnostic suitable for every interface."""


def resolve_cli() -> str:
    """Return the absolute path of the ``agy`` binary on PATH.

    Raises ``AgyError`` with the install link when it is missing.
    """
    binary = shutil.which("agy")
    if binary is None:
        raise AgyError(_CLI_MISSING)
    return str(Path(binary).absolute())


class _NativeUnavailable(AgyError):
    """The live Antigravity login can't be read safely; saved accounts still can (#56)."""


class _RecoveryRequired(AgyError):
    def __init__(self, recovery: UsageRecovery, *, attempted: bool = True) -> None:
        self.recovery = recovery
        self.attempted = attempted
        super().__init__(recovery.instruction)


class _UsageSkipped(Exception):
    """The snapshot deadline passed before a child could start."""


def _private_dir(path: Path) -> None:
    missing = []
    current = path
    while not current.exists():
        missing.append(current)
        current = current.parent
    for directory in reversed(missing):
        directory.mkdir(mode=0o700)
    if path.is_symlink() or not path.is_dir():
        raise AgyError("Antigravity storage directory is unsafe")
    path.chmod(0o700)


def _json_file(path: Path) -> dict:
    try:
        if path.is_symlink():
            raise ValueError
        document = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(document, dict):
            raise ValueError
        return document
    except (OSError, ValueError, UnicodeError):
        raise AgyError("Cannot read valid Antigravity account data") from None


def _encode(document: dict) -> str:
    return json.dumps(document, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def _doc_digest(document: dict) -> str:
    return hashlib.sha256(_encode(document).encode("utf-8")).hexdigest()


def _read_staged_credential(path: Path) -> Credential | None:
    if not path.exists() or path.is_symlink():
        return None
    try:
        return Credential.parse(_json_file(path))
    except AgyError:
        return None


def _read_staged_baseline_digest(path: Path, email: str) -> str | None:
    if not path.exists() or path.is_symlink():
        return None
    try:
        document = _json_file(path)
    except AgyError:
        return None
    if document.get("email") != email:
        return None
    digest = document.get("sha256")
    return digest if isinstance(digest, str) and digest else None


# Every refresh rewrites these; expires_in drifts by a second between two
# refreshes of the same grant, so it must not count as a durable difference.
_SHORT_LIVED_TOKEN_FIELDS = ("access_token", "expiry", "expires_in")


def _durable_fields(document: dict) -> dict:
    """Return credential fields excluding the short-lived access token and its lifetime."""
    durable = dict(document)
    token = document.get("token")
    if isinstance(token, dict):
        durable["token"] = {key: value for key, value in token.items()
                            if key not in _SHORT_LIVED_TOKEN_FIELDS}
    return durable


def _token_expiry_ts(document: dict) -> float | None:
    token = document.get("token")
    raw = token.get("expiry") if isinstance(token, dict) else None
    if not isinstance(raw, str) or not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return None
        return dt.timestamp()
    except (ValueError, OverflowError):
        return None


def _newer_access_credential(current: Credential, refreshed: Credential) -> Credential:
    """Between two copies with identical durable fields, keep the newer access token."""
    cur_ts = _token_expiry_ts(current.document)
    ref_ts = _token_expiry_ts(refreshed.document)
    if ref_ts is not None and (cur_ts is None or ref_ts > cur_ts):
        return refreshed
    return current


@dataclass(frozen=True)
class Credential:
    document: dict
    email: str

    @classmethod
    def parse(cls, document: dict) -> Credential:
        token = document.get("token")
        email = document.get("id_token_email")
        if (
            document.get("auth_method") != _AUTH_METHOD
            or not isinstance(email, str)
            or "@" not in email
            or any(ord(char) < 32 for char in email)
            or not isinstance(token, dict)
            or not isinstance(token.get("access_token"), str)
            or not token["access_token"]
            or not isinstance(token.get("refresh_token"), str)
            or not token["refresh_token"]
            or any(document.get(key) for key in ("wif_provider", "saved_wif_provider", "project_id", "region"))
        ):
            raise AgyError("Only personal Google OAuth Antigravity accounts are supported")
        expiry = token.get("expiry")
        if expiry is not None:
            try:
                if not isinstance(expiry, str):
                    raise ValueError
                parsed = datetime.fromisoformat(expiry.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    raise ValueError
            except ValueError:
                raise AgyError("Antigravity credentials have an invalid expiry") from None
        return cls(document, email.strip().lower())


def _keychain_account() -> str:
    """The Keychain account agy reads the live login from, the one a switch writes."""
    # Legacy when neither exists: every agy version reads it.
    return _ACCOUNT_UNIFIED if macos_keychain.item_exists(_SERVICE, _ACCOUNT_UNIFIED) else _ACCOUNT


@dataclass(frozen=True)
class NativeLogin:
    backend: str
    credential: Credential | None


def parse_usage(document: dict) -> dict:
    """Keep every group and bucket; never infer an account-wide quota."""
    try:
        command = document["command"]
        if document["status"] != "SUCCESS" or command["name"] != "usage":
            raise ValueError
        groups = command["data"]["groups"]
        if not isinstance(groups, list) or not groups:
            raise ValueError
        windows = []
        for group in groups:
            name, buckets = group["name"], group["buckets"]
            if not isinstance(name, str) or not name or not isinstance(buckets, list):
                raise ValueError
            for bucket in buckets:
                fraction = bucket["remaining_fraction"]
                window, reset = bucket["window"], bucket.get("reset_time")
                bucket_id, bucket_name = bucket["id"], bucket["name"]
                # A full, untouched bucket reports no reset time; it constrains nothing.
                if reset is None and fraction == 1 and not isinstance(fraction, bool):
                    continue
                if (
                    isinstance(fraction, bool)
                    or not isinstance(fraction, (int, float))
                    or not math.isfinite(fraction)
                    or not 0 <= fraction <= 1
                    # Unknown windows are kept; only weekly and 5h drive switching.
                    or not isinstance(window, str) or not window
                    or not isinstance(bucket_id, str)
                    or not isinstance(bucket_name, str)
                    or not isinstance(reset, str)
                ):
                    raise ValueError
                parsed_reset = datetime.fromisoformat(reset.replace("Z", "+00:00"))
                if parsed_reset.tzinfo is None:
                    raise ValueError
                windows.append({
                    "name": f"{name} · {window}",
                    "group": name,
                    "bucket_id": bucket_id,
                    "bucket_name": bucket_name,
                    "window": window,
                    "pct": (1 - fraction) * 100,
                    "resets_at": reset,
                })
        if not windows:
            raise ValueError
        return {"scoped": windows}
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        raise AgyError("Antigravity returned invalid or unavailable quota data") from None


class AgyAccountSwitcher:
    """Serialize only Antigravity operations; external writers remain independent."""

    def __init__(self, debug: bool = False) -> None:
        del debug
        self.backup_dir = paths.get_backup_root() / "agy"
        self.sequence_file = self.backup_dir / "accounts.json"
        self.lock_file = self.backup_dir / ".lock"

    def _lock(self) -> FileLock:
        _private_dir(self.backup_dir)
        if self.lock_file.is_symlink():
            raise AgyError("Antigravity lock path is unsafe")
        descriptor = os.open(self.lock_file, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(descriptor)
        self.lock_file.chmod(0o600)
        return FileLock(self.lock_file, timeout=_USAGE_TIMEOUT + 10)

    def _roster(self) -> dict:
        if not self.sequence_file.exists() and not self.sequence_file.is_symlink():
            return {"version": 1, "accounts": {}}
        data = _json_file(self.sequence_file)
        accounts = data.get("accounts")
        if type(data.get("version")) is not int or data["version"] != 1 or not isinstance(accounts, dict):
            raise AgyError("Invalid Antigravity account roster")
        emails = set()
        for number, account in accounts.items():
            if (
                not isinstance(number, str) or not number.isascii() or not number.isdigit() or len(number) > 9
                or str(int(number)) != number or int(number) < 1
                or not isinstance(account, dict)
                or not isinstance(account.get("email"), str)
                or "@" not in account["email"]
                or any(ord(char) < 32 for char in account["email"])
                or account["email"] != account["email"].strip().lower()
                or account.get("authMethod") != _AUTH_METHOD
                or account["email"] in emails
            ):
                raise AgyError("Invalid Antigravity account roster")
            emails.add(account["email"])
        return data

    @property
    def _stale_fallback_path(self) -> Path:
        return self.backup_dir / "stale-fallback.json"

    def _credential_path(self, number: str) -> Path:
        return self.backup_dir / f"account-{number}.json"

    def _saved(self, number: str, data: dict) -> Credential:
        credential = Credential.parse(_json_file(self._credential_path(number)))
        if credential.email != data["accounts"][number]["email"]:
            raise AgyError("Antigravity saved account identity changed")
        return credential

    def _write(self, path: Path, document: dict) -> None:
        try:
            _private_dir(path.parent)
            atomic_write_text(path, _encode(document), follow_symlinks=False)
        except OSError:
            raise AgyError("Cannot save Antigravity account data") from None

    def _capture(self, data: dict, credential: Credential) -> str:
        number = self._matching(data, credential)
        if number is None:
            number = str(max(map(int, data["accounts"]), default=0) + 1)
        path = self._credential_path(number)
        unchanged = False
        if path.exists() and not path.is_symlink():
            try:
                unchanged = _json_file(path) == credential.document
            except AgyError:
                unchanged = False
        if not unchanged:
            self._write(path, credential.document)
        # A re-capture on every switch must not drop the user's standby flag.
        standby = {"standby": True} if data["accounts"].get(number, {}).get("standby") else {}
        data["accounts"][number] = {"email": credential.email, "authMethod": _AUTH_METHOD, **standby}
        self._write(self.sequence_file, data)
        return number

    @staticmethod
    def _matching(data: dict, credential: Credential | None) -> str | None:
        if credential is None:
            return None
        return next((number for number, account in data["accounts"].items()
                     if account["email"] == credential.email), None)

    def _native(self) -> NativeLogin:
        if os.environ.get("AGY_ADC_AUTH", "").lower() == "true":
            raise AgyError("Antigravity ADC authentication is not supported for account switching")
        if "ANTIGRAVITY_GEMINI_DIR" in os.environ:
            raise AgyError("Antigravity config-root overrides are not supported")
        fallback = Path.home() / _RELATIVE_AUTH
        settings = fallback.parent / "settings.json"
        if settings.exists() or settings.is_symlink():
            if _json_file(settings).get("modelProvider") == "gemini":
                raise AgyError("Antigravity Gemini API-key mode is not supported for account switching")
        if fallback.is_symlink():
            raise AgyError("Antigravity fallback credential path is unsafe")
        if any(os.environ.get(key) for key in _SSH_KEYS):
            credential = Credential.parse(_json_file(fallback)) if fallback.exists() else None
            return NativeLogin("file", credential)
        if sys.platform != "darwin":
            raise AgyError("Native Antigravity switching requires macOS Keychain or an SSH file backend")
        marker = fallback.parent / "cache/antigravity-keyring-unavailable"
        if marker.exists():
            raise AgyError("Antigravity native backend is ambiguous; keyring-unavailable marker exists")
        raw = None
        for account in (_ACCOUNT_UNIFIED, _ACCOUNT):
            try:
                raw = macos_keychain.get_password(_SERVICE, account)
            except macos_keychain.KEYCHAIN_ERRORS:
                raise AgyError("Cannot read Antigravity native Keychain") from None
            if raw is not None:
                break
        credential = None
        if raw is not None:
            try:
                # Antigravity's Go keyring client wraps macOS values in prefixed base64.
                raw = raw.strip()
                prefix = "go-keyring-base64:"
                if raw.startswith(prefix):
                    raw = base64.b64decode(raw[len(prefix):], validate=True).decode("utf-8")
                document = json.loads(raw)
                if not isinstance(document, dict):
                    raise ValueError
            except (ValueError, TypeError):
                raise AgyError("Invalid Antigravity native credentials") from None
            credential = Credential.parse(document)
        if fallback.exists():
            file_credential = Credential.parse(_json_file(fallback))
            if (
                credential is None
                or file_credential.email != credential.email
                or file_credential.document["token"]["refresh_token"]
                != credential.document["token"]["refresh_token"]
            ):
                raise AgyError("Antigravity Keychain and fallback file conflict")
            # Same login as the Keychain: agy leaves this behind after one failed
            # Keychain save and never removes it. Left in place it would become
            # active after a switch if the Keychain ever failed, so keep a private
            # copy and remove it.
            self._write(self._stale_fallback_path, file_credential.document)
            # agy shares no lock with ccswap; never delete a login it wrote since.
            if fallback.exists() and _json_file(fallback) != file_credential.document:
                raise AgyError("Antigravity Keychain and fallback file conflict")
            try:
                fallback.unlink(missing_ok=True)
            except OSError:
                raise AgyError("Cannot move aside the stale Antigravity fallback file") from None
        return NativeLogin("keychain", credential)

    @staticmethod
    def _preflight(login: NativeLogin, target: Credential) -> None:
        if login.backend == "keychain":
            # The longer account name: the size check holds for either item.
            command = (f'add-generic-password -U -a "{_ACCOUNT_UNIFIED}" -s "{_SERVICE}" '
                       f'-X {_encode(target.document).encode("utf-8").hex()}\n')
            if len(command.encode("utf-8")) > macos_keychain.SECURITY_STDIN_LINE_LIMIT:
                raise AgyError("Antigravity credentials exceed the safe Keychain write size")

    @exit_guard.must_finish  # writes the live login; a quitting TUI must not cut it short
    def _activate(self, original: NativeLogin, target: Credential) -> None:
        if self._native() != original:
            raise AgyError("Antigravity native login changed externally; switch cancelled")
        failed = False
        try:
            if original.backend == "file":
                self._write(Path.home() / _RELATIVE_AUTH, target.document)
            else:
                macos_keychain.set_password(_SERVICE, _keychain_account(), _encode(target.document))
        except (AgyError, *macos_keychain.KEYCHAIN_ERRORS):
            failed = True
        try:
            observed = self._native()
        except AgyError:
            raise AgyError("Antigravity write could not be verified; native state was not overwritten again") from None
        if observed == NativeLogin(original.backend, target):
            return
        if observed != original:
            raise AgyError("Antigravity native login changed during write; external state was preserved")
        message = "Antigravity native write failed" if failed else "Antigravity native write did not persist"
        raise AgyError(message)

    @staticmethod
    def _resolve(identifier: str, data: dict) -> str:
        if identifier in data["accounts"]:
            return identifier
        matches = [number for number, account in data["accounts"].items()
                   if account["email"].lower() == identifier.lower()]
        if len(matches) != 1:
            raise AgyError("No unique saved Antigravity account matches that target")
        return matches[0]

    def add_account(self) -> None:
        with self._lock():
            data, login = self._roster(), self._native()
            if login.credential is None:
                raise AgyError("No Antigravity login found; sign in with agy first")
            number = self._capture(data, login.credential)
            cached = self._usage_cache(number)
            if cached["recovery"] is not None:
                cached.update(recovery=None, error=None, attemptedAt=None)
                self._write(self.backup_dir / f"usage-{number}.json", cached)
        print(f"Saved Antigravity account {number}: {login.credential.email}")

    def switch_to(self, identifier: str, json_output: bool = False) -> dict:
        with self._lock():
            data = self._roster()
            number = self._resolve(identifier, data)
            recovery = self._usage_cache(number)["recovery"]
            if recovery is not None:
                raise _RecoveryRequired(UsageRecovery(**recovery))
            target = self._saved(number, data)
            original = self._native()
            previous = self._matching(data, original.credential)
            if previous == number:
                target = original.credential
            self._preflight(original, target)
            source = previous
            if original.credential is not None:
                source = self._capture(data, original.credential)
            self._activate(original, target)
        if source != number:
            from ccswap.logging_config import log_switch

            log_switch(self.backup_dir.parent, "agy", source, number)
        payload = {"provider": "agy", "switched": True,
                   "from": {"number": int(previous) if previous else None,
                            "email": original.credential.email if original.credential else None},
                   "to": {"number": int(number), "email": target.email}, "reason": "requested",
                   "note": SWITCH_NOTE}
        if not json_output:
            print(f"Switched Antigravity to account {number}: {target.email}")
            print(payload["note"])
        return payload

    def remove_account(
        self, identifier: str, assume_yes: bool = False, shown: dict | None = None
    ) -> None:
        with self._lock():
            data = self._roster()
            number = self._resolve(identifier, data)
            check_shown(shown, number, data["accounts"][number]["email"])
            if not assume_yes and input(f"Remove saved Antigravity account {number}? [y/N] ").lower() != "y":
                return
            email = data["accounts"].pop(number)["email"]
            self._write(self.sequence_file, data)
            for path in (self._credential_path(number), self.backup_dir / f"usage-{number}.json"):
                path.unlink(missing_ok=True)
            stale = self._stale_fallback_path
            try:  # the set-aside fallback may hold this account's login too
                if stale.exists() and Credential.parse(_json_file(stale)).email == email:
                    stale.unlink()
            except (AgyError, OSError):
                pass
        print(f"Removed saved Antigravity account {number}")

    def set_account_standby(self, identifier: str, standby: bool) -> tuple[str, str]:
        """Flag a saved account as a reserve, or make it regular again; idempotent."""
        with self._lock():
            data = self._roster()
            number = self._resolve(identifier, data)
            record = data["accounts"][number]
            if bool(record.get("standby")) != standby:
                if standby:
                    record["standby"] = True
                else:
                    record.pop("standby")
                self._write(self.sequence_file, data)
            return number, record["email"]

    def standby_accounts(self) -> list[tuple[str, str]]:
        accounts = self._roster()["accounts"]
        return [(n, accounts[n]["email"]) for n in sorted(accounts, key=int) if accounts[n].get("standby")]

    def _list(self, data: dict) -> dict:
        login = self._native() if data["accounts"] else None
        active = self._matching(data, login.credential) if login else None
        accounts = []
        for number, account in sorted(data["accounts"].items(), key=lambda pair: int(pair[0])):
            self._saved(number, data)
            accounts.append({"number": int(number), "email": account["email"],
                             "authMode": _AUTH_METHOD, "active": number == active,
                             "standby": bool(account.get("standby"))})
        return {"provider": "agy", "activeAccountNumber": int(active) if active else None, "accounts": accounts}

    def list_payload(self, sort: str | None = None) -> dict:
        from ccswap.agy_autoswitch import gemini_windows  # it imports this module
        from ccswap.poll_policy import reset_sort_key

        error = None
        try:
            snapshot = self.accounts_snapshot()
        except _NativeUnavailable as exc:
            snapshot, error = self._cached_snapshot(), str(exc)
        accounts = list(snapshot.accounts)
        if sort:
            now = time.time()
            accounts.sort(key=lambda account: reset_sort_key(
                gemini_windows(account.usage.last_good, now), sort, now
            ))
        return {"schemaVersion": SCHEMA_VERSION, "provider": "agy",
                "activeAccountNumber": int(snapshot.active_number) if snapshot.active_number else None,
                "accounts": [{"number": int(account.number), "email": account.email,
                              "authMode": _AUTH_METHOD, "active": account.is_active,
                              "standby": account.standby,
                              **usage_row_fields(
                                  account.usage.decision_value(),
                                  usage_fetched_at=account.usage.fetched_at,
                                  usage_age_s=account.usage.age_s,
                                  last_good_usage=account.usage.last_good,
                                  last_error=account.usage.last_error),
                              "error": account.usage.last_error}
                             for account in accounts],
                **({"error": error} if error else {})}

    def _cached_snapshot(self) -> AccountsSnapshot:
        """Saved accounts with their cached usage: no native read, no fetch, no write."""
        with self._lock():
            data = self._roster()
            accounts = []
            for number in sorted(data["accounts"], key=int):
                entry = self._usage_entry(number, self._usage_cache(number), None, False, None)
                accounts.append(AccountSnapshot(number, data["accounts"][number]["email"], "Antigravity", "",
                                                False, "oauth", entry.recovery is None, entry))
        return AccountsSnapshot(None, tuple(accounts), time.time())

    def list_accounts(self, json_output: bool = False, sort: str | None = None) -> dict:
        payload = self.list_payload(sort)
        if json_output:
            print(json.dumps(payload, indent=2))
            return payload
        if payload.get("error"):
            print(f"{payload['error']}. Showing saved accounts with cached usage; "
                  "switching stays blocked until this is fixed (see docs/antigravity.md).")
        if not payload["accounts"]:
            print("No managed Antigravity accounts")
        else:
            mode = load_ui_settings(self.backup_dir.parent).effective_quota_display
            for account in payload["accounts"]:
                marker = " ● active" if account["active"] else ""
                marker += " (standby)" if account["standby"] else ""
                print(f"{account['number']:>2}  {account['email']}  [Antigravity]{marker}")
                for window in (account["usage"] or account.get("lastGoodUsage") or {}).get("scoped", []):
                    print(f"    {window['name']}: {mode.label(window['pct'])}")
                if account["error"]:
                    print(f"    {account['error']}")
        return payload

    def status(self, json_output: bool = False) -> dict:
        if self.sequence_file.exists():
            with self._lock():
                listing = self._list(self._roster())
        else:
            listing = self._list(self._roster())
        active = next((account for account in listing["accounts"] if account["active"]), None)
        payload = {"provider": "agy", "activeAccountNumber": listing["activeAccountNumber"],
                   "email": active["email"] if active else None,
                   "standby": bool(active and active["standby"])}
        if json_output:
            print(json.dumps(payload, indent=2))
        else:
            standby = " (standby)" if payload["standby"] else ""
            print(f"Active Antigravity: {active['email']}{standby}" if active else "No managed Antigravity account is active")
        return payload

    @exit_guard.must_finish  # saves a rotated login; a quitting TUI must not cut it short
    def _persist_refresh(
        self, number: str, baseline: Credential, refreshed: Credential,
        *, baseline_digest: str | None = None,
    ) -> Credential:
        if refreshed.email != baseline.email:
            raise AgyError("Antigravity usage returned a different account identity")
        path = self._credential_path(number)
        current = Credential.parse(_json_file(path))
        changed = (
            _doc_digest(current.document) != baseline_digest
            if baseline_digest is not None
            else current.document != baseline.document
        )
        if changed:
            if current.document == refreshed.document:
                return current
            if _durable_fields(current.document) == _durable_fields(refreshed.document):
                # Same refresh_token and durable metadata — only short-lived
                # access_token/expiry diverged across concurrent refreshes.
                winner = _newer_access_credential(current, refreshed)
                if winner.document != current.document:
                    self._write(path, winner.document)
                return winner
            recovery = self.backup_dir / f"refresh-conflict-{number}-{time.time_ns()}.json"
            self._write(recovery, refreshed.document)
            raise _RecoveryRequired(UsageRecovery("refresh-conflict", str(recovery.absolute())))
        self._write(path, refreshed.document)
        return refreshed

    def _sync_active_native_refresh(
        self, number: str, baseline: Credential, original: NativeLogin, refreshed: Credential
    ) -> Credential:
        if refreshed.email != baseline.email:
            raise AgyError("Antigravity usage returned a different account identity")
        observed = self._native()
        if observed.credential == refreshed:
            return refreshed
        if observed.credential is None or observed.credential.email != baseline.email:
            return refreshed
        if observed.credential != original.credential:
            if _durable_fields(refreshed.document) == _durable_fields(baseline.document):
                return observed.credential
            if _durable_fields(observed.credential.document) != _durable_fields(baseline.document):
                # Both sides rotated the refresh token; neither copy can be trusted to win.
                recovery = self.backup_dir / f"refresh-conflict-{number}-{time.time_ns()}.json"
                self._write(recovery, refreshed.document)
                raise _RecoveryRequired(UsageRecovery("refresh-conflict", str(recovery.absolute())))
            # The live login only refreshed its access token, so the child's rotation wins.
        self._preflight(observed, refreshed)
        self._activate(observed, refreshed)
        return refreshed

    def _invoke_usage(self, number: str, credential: Credential, active: bool,
                      timeout: float = _USAGE_TIMEOUT, *, deadline: float | None = None,
                      native_login: NativeLogin | None = None,
                      prompt: str = _USAGE_PROMPT) -> dict:
        if deadline is None:
            deadline = time.monotonic() + timeout
        cached = self._usage_cache(number)
        if cached["recovery"] is not None:
            raise _RecoveryRequired(UsageRecovery(**cached["recovery"]))
        binary = resolve_cli()
        original = native_login
        if active and original is None:
            pre = self._native()
            # Deliberately not ``pre``: pairing the live backend with the passed
            # credential sends a login that changed before the spawn to the
            # refresh-conflict path instead of letting the writeback overwrite it.
            original = NativeLogin(pre.backend, credential)
        # Beside the saved accounts, not TMPDIR: macOS purges /var/folders, and a
        # recovery marker can outlive the process that wrote it.
        directory = tempfile.TemporaryDirectory(prefix="ccswap-agy-", dir=self.backup_dir, delete=False)
        home = Path(directory.name)
        auth_path = home / _RELATIVE_AUTH
        pending = UsageRecovery("refresh-persistence", str(auth_path.absolute()))
        retain_state = False
        try:
            _private_dir(home)
            self._write(auth_path, credential.document)
            env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL", "SYSTEMROOT", "WINDIR", "TMPDIR") if key in os.environ}
            env.update(HOME=str(home), USERPROFILE=str(home), SSH_TTY="/dev/ccswap-usage")
            # In a fresh home agy thinks it never checked for updates, and its
            # updater's lock is in that home too: every call would start another
            # full download. Older agy versions accept only "true".
            env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
            if deadline <= time.monotonic():
                raise _UsageSkipped
            # The child may rotate its refresh token before returning or crashing.
            # A quitting TUI waits for it rather than leave that to recovery.
            exit_guard.pin()
            # Persist its private recovery location before granting it that chance.
            journal = dict(cached, recovery={"kind": pending.kind, "path": pending.path})
            self._write(self.backup_dir / f"usage-{number}.json", journal)
            retain_state = True
            # Float rounding can push this past the budget when a coarse clock hasn't ticked.
            timeout = min(deadline - time.monotonic(), timeout)
            if timeout <= 0:
                try:
                    self._write(self.backup_dir / f"usage-{number}.json", cached)
                except (AgyError, OSError):
                    raise _RecoveryRequired(pending, attempted=False) from None
                retain_state = False
                raise _UsageSkipped
            result = None
            failure = None
            try:
                def run(argv: list[str], limit: float):
                    return spawn.run([binary, *argv], cwd=home, env=env, capture_output=True,
                                     text=True, stdin=subprocess.DEVNULL, timeout=limit)

                if prompt == _USAGE_PROMPT:
                    result = run(["usage", "--json"], timeout)
                    # agy before 1.5.22 has no usage subcommand; its print mode runs /usage.
                    if result.returncode != 0 and _NO_USAGE_SUBCOMMAND in (result.stderr or ""):
                        remaining = min(timeout, deadline - time.monotonic())
                        if remaining <= 0:
                            raise subprocess.TimeoutExpired(binary, timeout)
                        result = run(["-p", prompt, "--output-format", "json"], remaining)
                else:
                    # A warm-up turn needs no slash commands.
                    result = run(["-p", prompt, "--output-format", "json",
                                  "--sandbox", "--disable-slash-commands"], timeout)
            except (OSError, subprocess.SubprocessError):
                failure = "Antigravity usage command failed or timed out"
            finally:
                try:
                    refreshed = Credential.parse(_json_file(auth_path))
                    to_persist = (
                        self._sync_active_native_refresh(number, credential, original, refreshed)
                        if active and original is not None and refreshed.document != credential.document
                        else refreshed
                    )
                    self._persist_refresh(number, credential, to_persist)
                except _RecoveryRequired as exc:
                    try:
                        self._record_recovery(number, dict(cached), exc.recovery)
                    except (AgyError, OSError):
                        raise _RecoveryRequired(pending) from None
                    retain_state = False
                    raise
                except (AgyError, OSError):
                    raise _RecoveryRequired(pending) from None
                try:
                    self._write(self.backup_dir / f"usage-{number}.json", cached)
                except (AgyError, OSError):
                    raise _RecoveryRequired(pending) from None
                retain_state = False
            if failure:
                raise AgyError(failure)
            if result is None or result.returncode != 0:
                raise AgyError("Antigravity usage command failed")
            if prompt != _USAGE_PROMPT:
                return {}
            try:
                document = json.loads(result.stdout)
            except (ValueError, TypeError):
                raise AgyError("Antigravity returned invalid quota JSON") from None
            return parse_usage(document)
        finally:
            if not retain_state:
                try:
                    directory.cleanup()
                except OSError:
                    # Saved auth or a durable conflict copy already owns custody.
                    pass

    def warm_up(self, number: str, email: str, prompt: str,
                claim: Callable[[dict], bool]) -> bool:
        """Send ``prompt`` as an inactive saved account through the usage custody path.

        ``claim`` sees the account's usage cache under the custody lock and
        returns True once it has recorded its own guard; only then does the child
        start. A rotated token, a conflict or a crash takes the ``/usage`` route.
        """
        with self._lock():
            deadline = time.monotonic() + _USAGE_TIMEOUT  # the roster and Keychain reads count too
            data = self._roster()
            if data["accounts"].get(number, {}).get("email") != email:
                return False
            # A rotation here would write the live Keychain login while agy sessions may refresh it too.
            if self._matching(data, self._native().credential) == number:
                return False
            cached = self._usage_cache(number)
            if cached["recovery"] is not None:
                return False
            saved = self._saved(number, data)
            if not claim(cached):
                return False
            self._invoke_usage(number, saved, False, deadline=deadline, prompt=prompt)
            return True

    def _usage_cache(self, number: str) -> dict:
        path = self.backup_dir / f"usage-{number}.json"
        cached = _json_file(path) if path.exists() else {}
        # Caches written before recovery state existed remain valid.
        cached.setdefault("recovery", None)
        self._validate_cache(cached)
        return cached

    def _record_recovery(self, number: str, cached: dict, recovery: UsageRecovery) -> None:
        cached.update(recovery={"kind": recovery.kind, "path": recovery.path},
                      error="Antigravity usage unavailable")
        self._write(self.backup_dir / f"usage-{number}.json", cached)

    def _reconcile_interrupted(
        self, number: str, cached: dict, data: dict,
        login: NativeLogin | None = None, active: str | None = None,
    ) -> NativeLogin | None:
        """Finish a usage refresh whose process died before its ``finally`` ran.

        Callers hold the agy lock, which every fetch holds until it clears its
        journal, and the kernel drops that lock when its holder dies. An orphaned
        agy child can outlive its parent, so the copy must also be older than any
        fetch could run. A saved file written after the copy (a switch captured a
        newer login) wins: the marker stays rather than restore an older token.
        So does a missing copy, the only proof of whether the child rotated it.
        """
        recovery = cached["recovery"]
        if recovery is None or recovery["kind"] != "refresh-persistence":
            return login
        retained = Path(recovery["path"])
        try:
            copied = retained.stat().st_mtime_ns
            # shortcut: an orphaned agy silent for 90s and then rotating still loses its token; track child pids if that shows up.
            if time.time_ns() - copied < 2 * _USAGE_TIMEOUT * 10**9:
                return login
            refreshed = Credential.parse(_json_file(retained))
            saved = self._saved(number, data)
            # An identical saved login has nothing left to restore, which also lets a
            # pass whose marker clear failed finish on retry despite its newer mtime.
            if saved.document != refreshed.document:
                # A tie keeps the marker: coarse filesystem timestamps can't order the two writes.
                if self._credential_path(number).stat().st_mtime_ns >= copied:
                    return login
                if number == active and login is not None:
                    if refreshed.email != saved.email:
                        return login
                    if login.credential == refreshed:
                        to_persist = refreshed
                    elif login.credential == saved:
                        self._preflight(login, refreshed)
                        self._activate(login, refreshed)
                        login = NativeLogin(login.backend, refreshed)
                        to_persist = refreshed
                    elif (login.credential is not None
                          and login.credential.email == saved.email
                          and _durable_fields(refreshed.document) == _durable_fields(saved.document)):
                        to_persist = login.credential
                    elif (login.credential is not None
                          and login.credential.email == saved.email
                          and _durable_fields(login.credential.document) == _durable_fields(saved.document)):
                        # The live login only refreshed its access token; the copy's rotation wins.
                        self._preflight(login, refreshed)
                        self._activate(login, refreshed)
                        login = NativeLogin(login.backend, refreshed)
                        to_persist = refreshed
                    else:
                        return login
                    self._persist_refresh(number, saved, to_persist)
                else:
                    self._persist_refresh(number, saved, refreshed)
        except (AgyError, OSError):
            return login
        if not self._clear_recovery_marker(number, cached):
            return login  # The credential now matches the copy, so the next pass clears the marker.
        parts = retained.relative_to(self.backup_dir).parts if retained.is_relative_to(self.backup_dir) else ()
        if len(parts) == 4 and parts[0].startswith("ccswap-agy-") and Path(*parts[1:]) == _RELATIVE_AUTH:
            shutil.rmtree(self.backup_dir / parts[0], ignore_errors=True)
        return login

    def _clear_recovery_marker(self, number: str, cached: dict) -> bool:
        """Persist the usage cache without its recovery marker; False if the write failed."""
        cleared = dict(cached, recovery=None, error=None, attemptedAt=None)
        try:
            self._write(self.backup_dir / f"usage-{number}.json", cleared)
        except (AgyError, OSError):
            return False
        cached.update(cleared)
        return True

    def _reconcile_conflict(self, number: str, cached: dict, data: dict) -> None:
        """Clear a refresh-conflict marker whose copy matches the saved login.

        Older releases recorded two refreshes of the same grant as a conflict.
        The copy stays on disk; any failure to read either side keeps the marker.
        """
        recovery = cached["recovery"]
        if recovery is None or recovery["kind"] != "refresh-conflict":
            return
        try:
            copy = Credential.parse(_json_file(Path(recovery["path"])))
            saved = self._saved(number, data)
        except (AgyError, OSError):
            return
        if copy.email == saved.email and _durable_fields(copy.document) == _durable_fields(saved.document):
            self._clear_recovery_marker(number, cached)

    def _usage_entry(self, number: str, cached: dict, credential: Credential | None,
                     active: bool, deadline: float | None,
                     native_login: NativeLogin | None = None) -> UsageEntry:
        now = time.time()
        fetched = cached.get("fetchedAt")
        previous_fetch = fetched
        attempted = cached.get("attemptedAt")
        diagnostic = cached.get("error")
        if (credential is not None and cached["recovery"] is None and deadline is not None
                and deadline > time.monotonic()
                and (attempted is None or now - attempted >= _POLL_SECONDS)):
            attempted_fetch = True
            try:
                cached["lastGood"] = self._invoke_usage(
                    number, credential, active, deadline=deadline, native_login=native_login
                )
                cached["fetchedAt"] = now
                cached["error"] = None
                diagnostic = None
            except _RecoveryRequired as exc:
                cached["recovery"] = {"kind": exc.recovery.kind, "path": exc.recovery.path}
                attempted_fetch = exc.attempted
                if attempted_fetch:
                    cached["error"] = "Antigravity usage unavailable"
            except _UsageSkipped:
                return self._usage_entry(number, cached, None, active, None)
            except AgyError as exc:
                diagnostic = str(exc)
                cached["error"] = diagnostic if diagnostic in _USAGE_ERRORS else "Antigravity usage unavailable"
            if attempted_fetch:
                cached["attemptedAt"] = now
            try:
                self._write(self.backup_dir / f"usage-{number}.json", cached)
            except (AgyError, OSError):
                if cached["recovery"] is None:
                    raise
            else:
                if cached.get("fetchedAt") == now and diagnostic is None:
                    usage_history.record(
                        self.backup_dir, "agy", number, usage_history.hashed_id(credential.email),
                        cached["lastGood"], now, previous_fetch,
                    )
            fetched = cached.get("fetchedAt")
        recovery = UsageRecovery(**cached["recovery"]) if cached["recovery"] is not None else None
        if recovery is not None:
            diagnostic = recovery.instruction
        return UsageEntry(last_good=cached.get("lastGood"), fetched_at=fetched,
                          age_s=now - fetched if isinstance(fetched, (int, float)) else None,
                          last_attempt_at=cached.get("attemptedAt"), last_error=diagnostic,
                          recovery=recovery)

    @staticmethod
    def _validate_cache(cached: dict) -> None:
        try:
            for key in ("fetchedAt", "attemptedAt"):
                value = cached.get(key)
                if value is not None and (type(value) not in (int, float) or not math.isfinite(value) or value < 0):
                    raise ValueError
            if cached.get("error") is not None and cached["error"] not in _USAGE_ERRORS:
                raise ValueError
            recovery = cached.get("recovery")
            if recovery is not None:
                if (not isinstance(recovery, dict) or set(recovery) != {"kind", "path"}
                        or recovery["kind"] not in ("refresh-conflict", "refresh-persistence")
                        or not isinstance(recovery["path"], str)
                        or not Path(recovery["path"]).is_absolute()
                        or any(ord(char) < 32 or ord(char) == 127 for char in recovery["path"])):
                    raise ValueError
            last_good = cached.get("lastGood")
            if last_good is None:
                return
            windows = last_good["scoped"]
            if not isinstance(windows, list) or not windows:
                raise ValueError
            for window in windows:
                pct = window["pct"]
                if type(pct) not in (int, float) or not math.isfinite(pct) or not 0 <= pct <= 100:
                    raise ValueError
                if not isinstance(window["window"], str) or not window["window"]:
                    raise ValueError
                if any(not isinstance(window[key], str) for key in ("name", "group", "bucket_id", "bucket_name", "resets_at")):
                    raise ValueError
                if datetime.fromisoformat(window["resets_at"].replace("Z", "+00:00")).tzinfo is None:
                    raise ValueError
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
            raise AgyError("Invalid Antigravity usage cache") from None

    def accounts_snapshot(self, fetch: set[str] | None = None) -> AccountsSnapshot:
        if not self.sequence_file.exists() and not self.sequence_file.is_symlink():
            return AccountsSnapshot(None, (), time.time())
        with self._lock():
            deadline = time.monotonic() + _USAGE_TIMEOUT
            data = self._roster()
            try:
                login = self._native() if data["accounts"] else None
            except AgyError as exc:
                raise _NativeUnavailable(str(exc)) from None
            active = self._matching(data, login.credential) if login else None
            accounts = []
            caches = {number: self._usage_cache(number) for number in data["accounts"]}
            ordered = sorted(data["accounts"], key=lambda number:
                             (caches[number].get("attemptedAt") is not None,
                              caches[number].get("attemptedAt") or 0, int(number)))
            for number in ordered:
                account, cached = data["accounts"][number], caches[number]
                credential = None
                login = self._reconcile_interrupted(number, cached, data, login=login, active=active)
                self._reconcile_conflict(number, cached, data)
                if cached["recovery"] is None:
                    saved = self._saved(number, data)
                    credential = login.credential if number == active and login else saved
                    if credential != saved:
                        try:
                            self._persist_refresh(number, saved, credential)
                        except _RecoveryRequired as exc:
                            self._record_recovery(number, cached, exc.recovery)
                selected_deadline = deadline if fetch is None or number in fetch else None
                entry = self._usage_entry(number, cached, credential, number == active, selected_deadline,
                                          native_login=login if number == active else None)
                accounts.append(AccountSnapshot(number, account["email"], "Antigravity", "", number == active,
                                                "oauth", entry.recovery is None, entry,
                                                standby=bool(account.get("standby"))))
            self._reap_orphan_tempdirs()
            return AccountsSnapshot(active, tuple(sorted(accounts, key=lambda account: int(account.number))), time.time())

    def snapshot_stamp(self) -> tuple | None:
        """Change token for the files :meth:`accounts_snapshot` reads, None when
        the native login is in the macOS Keychain, which leaves none to watch."""
        roster = stat_stamp([self.sequence_file])
        if sys.platform == "darwin" and (self.sequence_file.exists() or self.sequence_file.is_symlink()):
            return None
        native = Path.home() / _RELATIVE_AUTH
        try:
            saved = sorted(p for p in self.backup_dir.iterdir() if p.suffix == ".json")
        except OSError:
            saved = []
        return roster, stat_stamp([native, native.parent / "settings.json", *saved])

    def snapshot_due_at(self, snapshot: AccountsSnapshot, *, store_only: bool = False) -> float:
        """When :meth:`accounts_snapshot` is worth another pass although no file
        changed: once an account may be polled, and right away for one with an
        interrupted refresh to finish."""
        due = snapshot.taken_at + _ORPHAN_TEMPDIR_GRACE_S
        for acc in snapshot.accounts:
            if acc.usage.recovery is not None:
                return snapshot.taken_at
            if not store_only:
                due = min(due, (acc.usage.last_attempt_at or 0.0) + _POLL_SECONDS)
        return due

    def _reap_orphan_tempdirs(self, *, grace_s: float = _ORPHAN_TEMPDIR_GRACE_S) -> int:
        """Remove stale ``ccswap-agy-*`` temp directories left by detached updaters.

        Must be called while holding ``self._lock()``. Skips any directory
        referenced by a ``usage-*.json`` recovery marker, any directory still
        containing an auth token file, and any directory touched within
        ``grace_s``. Aborts silently if any ``usage-*.json`` cannot be read so
        an unreadable recovery marker can never lead to deleting its directory.
        """
        protected: set[str] = set()
        try:
            usage_files = list(self.backup_dir.glob("usage-*.json"))
        except OSError:
            return 0
        for usage_file in usage_files:
            try:
                cached = _json_file(usage_file)
            except AgyError:
                return 0
            recovery = cached.get("recovery")
            if isinstance(recovery, dict) and isinstance(recovery.get("path"), str):
                recovery_path = Path(recovery["path"])
                if recovery_path.is_relative_to(self.backup_dir):
                    parts = recovery_path.relative_to(self.backup_dir).parts
                    if parts and parts[0].startswith("ccswap-agy-"):
                        protected.add(parts[0])
        cutoff = time.time() - grace_s
        removed = 0
        try:
            entries = list(self.backup_dir.iterdir())
        except OSError:
            return 0
        for entry in entries:
            if not entry.name.startswith("ccswap-agy-") or entry.name in protected:
                continue
            try:
                if entry.is_symlink() or not entry.is_dir():
                    continue
                if (entry / _RELATIVE_AUTH).exists() or (entry / _RELATIVE_AUTH).is_symlink():
                    continue
                newest = entry.stat().st_mtime
                for root, dirs, files in os.walk(entry, followlinks=False):
                    root_path = Path(root)
                    for name in (*dirs, *files):
                        try:
                            st = (root_path / name).lstat()
                            if st.st_mtime > newest:
                                newest = st.st_mtime
                        except OSError:
                            continue
                if newest > cutoff:
                    continue
                shutil.rmtree(entry, ignore_errors=True)
                if not entry.exists():
                    removed += 1
            except OSError:
                continue
        return removed

    def usage_status(self, json_output: bool = False) -> dict:
        snapshot = self.accounts_snapshot()
        payload = {"provider": "agy", "accounts": [
            {"number": int(account.number), "email": account.email, "active": account.is_active,
             "usage": account.usage.last_good, "error": account.usage.last_error}
            for account in snapshot.accounts]}
        if json_output:
            print(json.dumps(payload, indent=2))
        elif not snapshot.accounts:
            print("No managed Antigravity accounts")
        else:
            mode = load_ui_settings(self.backup_dir.parent).effective_quota_display
            for account in snapshot.accounts:
                print(f"{account.number}  {account.email}")
                for window in (account.usage.last_good or {}).get("scoped", []):
                    print(f"  {window['name']}: {mode.label(window['pct'])}; resets {window['resets_at']}")
                if account.usage.last_error:
                    print(f"  {account.usage.last_error}")
        return payload

    def read_cached_accounts(self) -> tuple[dict, dict[str, dict]]:
        """Read ``accounts.json`` and cached ``usage-*.json`` without invoking ``agy``."""
        data = self._roster()
        caches = {number: self._usage_cache(number) for number in data["accounts"]}
        return data, caches

    def auto_pick_account(
        self,
        *,
        threshold: float,
        reserve_5h: float = 0.0,
        reserve_7d: float = 0.0,
        record_lease: bool = True,
        hard_ceiling: float | None = None,
        gates: dict[str, float] | None = None,
        strategy: str = "best",
    ) -> tuple[str, str, int, float | None] | None:
        """Pick a saved Antigravity account below ``threshold`` from cache.

        ``gates`` maps a lowercased window label (``"5h"``, ``"weekly"``) to its
        own threshold, the same per-window gates AgyAutoSwitchEngine applies;
        a window without an entry uses ``threshold``. The ``hard_ceiling`` tier
        keeps only the gates stricter than ``threshold``, as ``ccswap run`` does.

        Ranks by cached usage. A short file-locked launch lease (15s) spreads
        simultaneous ``ccswap agy run`` calls across accounts. A pending refresh
        journal can make the picker wait for an in-flight quota poll.
        Running agy sessions are not counted, so after 15s the
        pick is lowest usage only. The returned count is the number of unexpired
        leases on the picked account, not live sessions.

        ``strategy="consume-first"`` (the autoswitch setting) drains one account
        at a time instead: soonest weekly reset hour first, then the most weekly
        quota already used, then slot order. Leases do not spread launches under
        it; they still count against the reserve gates, so a burst cannot push
        the drained account past its threshold.
        """
        from ccswap.agy_autoswitch import MAX_USAGE_AGE_S, gemini_windows
        from ccswap.poll_policy import parse_reset_ts

        consume_first = strategy == "consume-first"

        data, caches = self.read_cached_accounts()
        # A poll journals refresh-persistence under the account lock before
        # running agy. Don't skip a healthy account or use the higher ceiling
        # just because we saw that temporary marker. A marker that survives
        # the locked reread is real recovery and still excludes the account.
        if any((c.get("recovery") or {}).get("kind") == "refresh-persistence" for c in caches.values()):
            with self._lock():
                data, caches = self.read_cached_accounts()
        accounts = data.get("accounts") or {}
        if not accounts:
            return None

        sessions_root = self.backup_dir / "sessions"
        _private_dir(sessions_root)
        lease_lock = sessions_root / ".launch-leases.lock"
        lease_file = sessions_root / ".launch-leases.json"
        lease_ttl = 15.0

        def _select(*, write_lease: bool) -> tuple[str, str, int, float | None] | None:
            now = time.time()
            try:
                raw_leases = json.loads(lease_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw_leases = []
            if not isinstance(raw_leases, list):
                raw_leases = []
            pruned = [
                e for e in raw_leases
                if isinstance(e, dict)
                and isinstance(e.get("slot"), str)
                and isinstance(e.get("ts"), (int, float))
                and now - float(e["ts"]) < lease_ttl
            ]
            lease_counts: dict[str, int] = {}
            for e in pruned:
                lease_counts[e["slot"]] = lease_counts.get(e["slot"], 0) + 1

            def _rank(
                limit: float,
                r5: float,
                r7: float,
                *,
                require_known: bool = False,
                window_gates: dict[str, float] | None = None,
            ):
                ranked = []
                regular_found = False
                for order, (num, meta) in enumerate(sorted(accounts.items(), key=lambda kv: int(kv[0]))):
                    cached = caches.get(num) or {}
                    if cached.get("recovery") is not None:
                        continue
                    is_standby = bool(meta.get("standby"))
                    count = lease_counts.get(num, 0)
                    windows = gemini_windows(cached.get("lastGood"), now)
                    # Same age limit as AgyAutoSwitchEngine. An old reading still
                    # rejects through its unexpired windows, since quota only grows
                    # until the reset, but never ranks: a low old value says nothing
                    # about the room the account has now.
                    fetched = cached.get("fetchedAt")
                    fresh = (
                        isinstance(fetched, (int, float))
                        and not isinstance(fetched, bool)
                        and now - float(fetched) <= MAX_USAGE_AGE_S
                    )
                    over = False
                    for label, pct, _ in windows:
                        reserve = r5 if label == "5h" else r7
                        gate = (window_gates or {}).get(label.lower(), limit)
                        if pct + count * reserve >= gate:
                            over = True
                            break
                    if over:
                        continue
                    used = max((pct for _, pct, _ in windows), default=None) if fresh else None
                    if require_known and used is None:
                        continue
                    if not is_standby:
                        regular_found = True
                    if consume_first:
                        weekly = [(pct, reset) for label, pct, reset in windows if label == "Weekly"]
                        reset_ts = parse_reset_ts(weekly[0][1]) if weekly and fresh else None
                        reset_hour = (
                            int(reset_ts // 3600) if reset_ts is not None and reset_ts > now
                            else float("inf")
                        )
                        weekly_used = weekly[0][0] if weekly and fresh else 0.0
                        # Same hour = tie, as in the autoswitch engine's consume-first.
                        primary, secondary = reset_hour, -weekly_used
                    else:
                        primary, secondary = count, used if used is not None else 0.0
                    ranked.append((
                        is_standby,
                        used is None,
                        primary,
                        secondary,
                        order,
                        num,
                        str(meta.get("email", "")),
                        used,
                        count,
                    ))
                if regular_found:
                    ranked = [r for r in ranked if not r[0]]
                return ranked

            first_limit, first_gates = threshold, gates
            if hard_ceiling is not None:
                # The ceiling bounds the first pick too, not only the fallback.
                first_limit = min(threshold, hard_ceiling)
                first_gates = {k: min(v, hard_ceiling) for k, v in (gates or {}).items()}
            ranked = _rank(first_limit, reserve_5h, reserve_7d, window_gates=first_gates)
            if not ranked and hard_ceiling is not None and hard_ceiling > threshold:
                strict = {k: min(v, hard_ceiling) for k, v in (gates or {}).items() if v < threshold}
                ranked = _rank(hard_ceiling, 0.0, 0.0, require_known=True, window_gates=strict)
            if not ranked:
                return None
            *_, num, email, used, count = min(ranked, key=lambda r: r[:5])
            if write_lease:
                pruned.append({"slot": num, "ts": now})
                atomic_write_text(
                    lease_file,
                    json.dumps(pruned, ensure_ascii=True, separators=(",", ":")),
                )
            return num, email, count, used

        if record_lease:
            try:
                with FileLock(lease_lock, timeout=_LAUNCH_LEASE_LOCK_TIMEOUT_S):
                    return _select(write_lease=True)
            except LockError:
                logging.getLogger(__name__).warning(
                    "Launch lease lock busy at %s; selecting account without recording a lease",
                    lease_lock,
                )
                return _select(write_lease=False)
        return _select(write_lease=False)

    def _stage_tokens(
        self,
        number: str,
        token_paths: list[Path],
        baseline_path: Path,
    ) -> None:
        # Hold the account lock for the whole reconcile, and refuse to stage
        # while a recovery is pending: the saved credential may be older than
        # the one kept in the recovery file, and a new conflict here would
        # overwrite the existing recovery marker.
        with self._lock():
            pending = self._usage_cache(number)["recovery"]
            if pending is not None:
                raise _RecoveryRequired(UsageRecovery(**pending))
            credential = self._saved(number, self._roster())
            baseline_digest = _read_staged_baseline_digest(baseline_path, credential.email)
            staged_by_path = {path: _read_staged_credential(path) for path in token_paths}
            candidates: list[Credential] = []
            seen_digests: set[str] = set()
            for staged in staged_by_path.values():
                if staged is None or staged.email != credential.email:
                    continue
                digest = _doc_digest(staged.document)
                if baseline_digest is not None and digest == baseline_digest:
                    continue
                if staged.document == credential.document:
                    continue
                if digest not in seen_digests:
                    seen_digests.add(digest)
                    candidates.append(staged)
            reconciled = credential
            if candidates:
                try:
                    # Merge the staged copies with each other first, so each one
                    # is checked against the original baseline, never against a
                    # sibling persisted a moment earlier.
                    candidate = candidates[0]
                    for other in candidates[1:]:
                        if _durable_fields(other.document) != _durable_fields(candidate.document):
                            # Keep aside a copy the saved login lacks: one that merely
                            # matches it would read as a false conflict and be cleared.
                            kept = other
                            if _durable_fields(other.document) == _durable_fields(credential.document):
                                kept = candidate
                            recovery = self.backup_dir / f"refresh-conflict-{number}-{time.time_ns()}.json"
                            self._write(recovery, kept.document)
                            raise _RecoveryRequired(
                                UsageRecovery("refresh-conflict", str(recovery.absolute()))
                            )
                        candidate = _newer_access_credential(candidate, other)
                    reconciled = self._persist_refresh(
                        number,
                        credential,
                        candidate,
                        baseline_digest=baseline_digest,
                    )
                except _RecoveryRequired as exc:
                    try:
                        self._record_recovery(number, self._usage_cache(number), exc.recovery)
                    except (AgyError, OSError):
                        pass
                    raise
            for path, existing in staged_by_path.items():
                if existing is None or existing.document != reconciled.document:
                    self._write(path, reconciled.document)
            reconciled_digest = _doc_digest(reconciled.document)
            if baseline_digest != reconciled_digest:
                self._write(baseline_path, {"email": reconciled.email, "sha256": reconciled_digest})

    def stage_session_dir(
        self,
        number: str,
        tail: list[str],
    ) -> tuple[Path, list[str], dict[str, str]]:
        """Prepare an isolated per-account directory and env for ``ccswap agy run``.

        When ``tail`` carries ``--gemini-dir <profileDir>`` (as T3 Code passes to
        ``agy acp``), stages a private per-account, per-profile directory under
        ``~/.claude-swap-backup/agy/sessions/<num>-<slug>-<profileHash>`` with an
        isolated ``0o600`` ``antigravity-oauth-token`` while symlinking shared T3
        state (``config``, ``conversations``, ``brain``, ``builtin``,
        ``annotations``, ``worktrees``, ``skills``, etc.) back to ``<profileDir>``.
        """
        data = self._roster()
        meta = (data.get("accounts") or {}).get(number)
        if not isinstance(meta, dict):
            raise AgyError(f"Antigravity account {number} not found")
        credential = self._saved(number, data)
        email = credential.email
        slug = "".join(c if c.isalnum() or c in "._-" else "_" for c in email)
        sessions_root = self.backup_dir / "sessions"
        _private_dir(sessions_root)

        gemini_dir_idx: int | None = None
        gemini_dir_val: str | None = None
        app_data_dir = "antigravity-acp"
        rewritten = list(tail)
        i = 0
        while i < len(rewritten):
            arg = rewritten[i]
            if arg == "--gemini-dir" and i + 1 < len(rewritten):
                gemini_dir_idx = i + 1
                gemini_dir_val = rewritten[i + 1]
                i += 2
            elif arg.startswith("--gemini-dir="):
                gemini_dir_idx = i
                gemini_dir_val = arg.split("=", 1)[1]
                i += 1
            elif arg == "--app-data-dir" and i + 1 < len(rewritten):
                app_data_dir = rewritten[i + 1]
                i += 2
            elif arg.startswith("--app-data-dir="):
                app_data_dir = arg.split("=", 1)[1]
                i += 1
            else:
                i += 1

        # The token is written under stage/<app_data_dir>, so the value must be
        # a plain relative path that stays inside the stage. An absolute path or
        # a ".." segment would point the write at the shared profile instead.
        app_data_path = Path(app_data_dir)
        if (
            not app_data_dir
            or app_data_path.is_absolute()
            or app_data_path.anchor
            or not app_data_path.parts
            or ".." in app_data_path.parts
        ):
            raise AgyError(
                f"--app-data-dir must be a relative path inside the session directory, got {app_data_dir!r}"
            )

        if gemini_dir_val is not None:
            # Absolute, so the staged links resolve from the launch directory
            # rather than from the link's own parent.
            src_root = Path(gemini_dir_val).resolve()
            profile_tag = hashlib.sha256(str(src_root).encode("utf-8")).hexdigest()[:12]
            stage = sessions_root / f"{number}-{slug}-{profile_tag}"
        else:
            src_root = None
            stage = sessions_root / f"{number}-{slug}"

        stage_lock = sessions_root / f".stage-{stage.name}.lock"
        baseline_path = sessions_root / f".stage-{stage.name}.baseline.json"
        with FileLock(stage_lock, timeout=_STAGE_LOCK_TIMEOUT_S):
            _private_dir(stage)
            if src_root is not None:
                src_app = src_root / app_data_dir
                dst_app = stage / app_data_dir
                _private_dir(dst_app)
                src_app.mkdir(parents=True, exist_ok=True)
                # Create shared dirs and link shared files even before they exist,
                # so anything agy creates later lands in the shared profile.
                for shared_dir in ("conversations", "brain", "builtin", "annotations", "worktrees", "implicit", "mcp", "persistent_terminals"):
                    src_item = src_app / shared_dir
                    src_item.mkdir(parents=True, exist_ok=True)
                    _ensure_symlink(dst_app / shared_dir, src_item)
                for shared_file in ("settings.json", "installation_id", "conversation_summaries.db", "conversation_summaries.db-shm", "conversation_summaries.db-wal"):
                    src_item = src_app / shared_file
                    dst_item = dst_app / shared_file
                    # A stage from before this fix may hold a private copy; adopt it
                    # as the shared one. SQLite files stay put: moving a db apart
                    # from its live WAL could lose writes.
                    if (
                        shared_file in ("settings.json", "installation_id")
                        and not src_item.exists()
                        and dst_item.is_file()
                        and not dst_item.is_symlink()
                    ):
                        os.replace(dst_item, src_item)
                    _ensure_symlink(dst_item, src_item)
                src_config = src_root / "config"
                src_config.mkdir(parents=True, exist_ok=True)
                _ensure_config_symlink(stage / "config", src_config)
                src_cli_skills = src_root / "antigravity-cli" / "skills"
                if src_cli_skills.exists():
                    _private_dir(stage / "antigravity-cli")
                    _ensure_symlink(stage / "antigravity-cli" / "skills", src_cli_skills)
                # Isolated per-account file tokens (never symlinked).
                token_paths = list(dict.fromkeys((
                    dst_app / "antigravity-oauth-token",
                    stage / "antigravity-cli" / "antigravity-oauth-token",
                )))
                self._stage_tokens(number, token_paths, baseline_path)
                if gemini_dir_idx is not None:
                    if rewritten[gemini_dir_idx].startswith("--gemini-dir="):
                        rewritten[gemini_dir_idx] = f"--gemini-dir={stage}"
                    else:
                        rewritten[gemini_dir_idx] = str(stage)
                env_updates = dict(_STAGED_AGY_ENV, GEMINI_HOME=str(stage))
            else:
                real_home = Path.home()
                real_gemini_cfg = real_home / ".gemini" / "config"
                has_real_gemini_cfg = real_gemini_cfg.is_dir()
                if has_real_gemini_cfg:
                    _private_dir(stage / ".gemini")
                    _ensure_config_symlink(stage / ".gemini" / "config", real_gemini_cfg)
                    _ensure_config_symlink(stage / "config", real_gemini_cfg)
                token_paths = [
                    stage / _RELATIVE_AUTH,
                    stage / "antigravity-acp" / "antigravity-oauth-token",
                ]
                self._stage_tokens(number, token_paths, baseline_path)
                _link_home_entries(
                    stage,
                    real_home,
                    self.backup_dir,
                    skip_names={".gemini", "config"} if has_real_gemini_cfg else {".gemini"},
                )
                env_updates = {
                    "HOME": str(stage),
                    "USERPROFILE": str(stage),
                    # Force agy onto its file token backend so it reads the staged
                    # token instead of the shared macOS Keychain.
                    "SSH_TTY": "/dev/ccswap-run",
                    **_STAGED_AGY_ENV,
                    "GEMINI_HOME": str(stage),
                }
        return stage, rewritten, env_updates


def _is_boilerplate_agy_config(path: Path, src_config: Path) -> bool:
    """Return True when ``path`` only holds auto-generated empty Antigravity config files."""
    if path.is_symlink() or not path.is_dir():
        return False
    allowed = {".migrated", "config.json", "mcp_config.json", "projects"}
    try:
        entries = list(path.iterdir())
    except OSError:
        return False
    for entry in entries:
        if entry.is_symlink() or entry.name not in allowed:
            return False
        try:
            if entry.name == ".migrated":
                if not entry.is_file() or entry.stat().st_size != 0:
                    return False
            elif entry.name == "mcp_config.json":
                if not entry.is_file():
                    return False
                raw = entry.read_text(encoding="utf-8").strip()
                if raw:
                    parsed = json.loads(raw)
                    if not isinstance(parsed, dict):
                        return False
                    if parsed and parsed != {"mcpServers": {}}:
                        return False
            elif entry.name == "config.json":
                if not entry.is_file():
                    return False
                raw_bytes = entry.read_bytes()
                src_cfg_file = src_config / "config.json"
                if raw_bytes.strip():
                    if src_cfg_file.is_file() and src_cfg_file.read_bytes() == raw_bytes:
                        continue
                    parsed = json.loads(raw_bytes.decode("utf-8"))
                    if parsed not in ({}, {"plugins": {"swarm": {"enabled": True}}}):
                        return False
            elif entry.name == "projects":
                if not entry.is_dir():
                    return False
                for proj in entry.iterdir():
                    if proj.is_symlink() or not proj.is_file() or proj.name != "default-cli-project.json":
                        return False
                    proj_doc = json.loads(proj.read_text(encoding="utf-8"))
                    if proj_doc != {
                        "id": "default-cli-project",
                        "name": "CLI Project",
                        "projectResources": {},
                    }:
                        return False
        except (OSError, ValueError):
            return False
    return True


def _ensure_config_symlink(link_path: Path, target: Path) -> None:
    """Symlink ``link_path -> target``, safely healing boilerplate or backing up custom dirs."""
    try:
        target_resolved = target.resolve()
    except OSError:
        target_resolved = target
    if link_path.is_symlink():
        try:
            if link_path.resolve() == target_resolved:
                return
        except OSError:
            pass
        link_path.unlink()
    elif link_path.exists():
        try:
            if link_path.resolve() == target_resolved:
                return
        except OSError:
            pass
        if _is_boilerplate_agy_config(link_path, target):
            shutil.rmtree(link_path)
        else:
            stamp = int(time.time())
            backup = link_path.with_name(f"{link_path.name}.ccswap-backup-{stamp}")
            suffix = 1
            while backup.exists() or backup.is_symlink():
                backup = link_path.with_name(f"{link_path.name}.ccswap-backup-{stamp}-{suffix}")
                suffix += 1
            link_path.rename(backup)
    link_path.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(str(target), str(link_path))


def _ensure_symlink(link_path: Path, target: Path) -> None:
    """Create or update a symlink ``link_path -> target`` without touching target."""
    if link_path.is_symlink():
        try:
            if link_path.resolve() == target.resolve():
                return
        except OSError:
            pass
        link_path.unlink()
    elif link_path.exists():
        return
    link_path.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(str(target), str(link_path))


def _link_home_entries(
    stage: Path,
    real_home: Path,
    backup_dir: Path,
    *,
    skip_names: frozenset[str] | set[str] = frozenset({".gemini"}),
) -> None:
    """Symlink top-level entries of ``real_home`` into ``stage`` for standalone runs.

    Keeps dotfiles like ``~/.gitconfig``, ``~/.ssh``, ``~/.npmrc``, and ``~/.config``
    working when ``HOME`` points at ``stage``. Skips ``skip_names`` (at least
    ``.gemini``), existing non-symlink entries in ``stage``, and any entry whose
    resolved path contains ``stage`` or ``backup_dir`` to avoid a self-referential link.
    """
    try:
        stage_resolved = stage.resolve()
        backup_resolved = backup_dir.resolve()
        entries = list(real_home.iterdir())
    except OSError:
        return
    for entry in entries:
        if entry.name in skip_names:
            continue
        dst = stage / entry.name
        try:
            if dst.exists() and not dst.is_symlink():
                continue
            entry_resolved = entry.resolve()
            if (
                stage_resolved.is_relative_to(entry_resolved)
                or backup_resolved.is_relative_to(entry_resolved)
            ):
                continue
            _ensure_symlink(dst, entry)
        except OSError:
            continue
