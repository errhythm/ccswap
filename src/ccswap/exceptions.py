"""Custom exceptions for Claude Switch."""


class ClaudeSwitchError(Exception):
    """Base exception for Claude Switch errors."""



class CredentialError(ClaudeSwitchError):
    """Error related to credential operations."""



class CredentialReadError(CredentialError):
    """Failed to read credentials."""



class CredentialWriteError(CredentialError):
    """Failed to write credentials."""



class ConfigError(ClaudeSwitchError):
    """Error related to configuration operations."""



class SwitchError(ClaudeSwitchError):
    """Error during account switch operation."""



class TargetSlotError(SwitchError):
    """A fault of the target slot alone, found before anything reaches the live
    login: auto-switch passes over the slot and tries the next."""



class SessionError(ClaudeSwitchError):
    """Error setting up or launching a session-mode profile."""



class LockError(ClaudeSwitchError):
    """Error acquiring lock."""



class ClaudeCodeLockTimeout(LockError):
    """Timed out acquiring one of Claude Code's own advisory locks.

    Raised when ``~/.claude.lock`` / ``~/.claude.json.lock`` stays held past
    our bounded wait — usually Claude Code mid-token-refresh. Nothing has been
    mutated when this raises; the operation is safe to retry.
    """



class AccountNotFoundError(ClaudeSwitchError):
    """Account not found."""



class ValidationError(ClaudeSwitchError):
    """Validation error."""



class TransferError(ClaudeSwitchError):
    """Error during account export or import."""



class MigrationError(ClaudeSwitchError):
    """Error migrating the backup directory between layouts (e.g. legacy → XDG)."""



class MigrationIncomplete(ClaudeSwitchError):
    """A one-time data migration could not finish for every record.

    Raised by run-once migrations (see ``migrations.py``) when some entries
    failed or the source backend was inaccessible. The migration runner treats
    this as "not applied" so the migration is retried on the next run rather
    than being recorded as done with records left behind.
    """
