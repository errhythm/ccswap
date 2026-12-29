"""Logging configuration for Claude Swap."""

import contextlib
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path


def _open_owner_only(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)


class _LazyDirRotatingFileHandler(RotatingFileHandler):
    """RotatingFileHandler that creates its parent dir on first emit.

    Keeps the backup root from being materialized just because the switcher
    was instantiated. Necessary so a no-op run (e.g. ``cswap --status`` with
    no managed accounts) doesn't lay down ``cache/`` or log files inside the
    XDG path, which would later trip the legacy → XDG migration collision
    check if a legacy directory appeared between runs.

    Log lines can name an account by its email, so the directory is created
    0700 and the file 0600. A rollover opens its new file here too, and a
    rotated copy keeps the mode of the file it was.
    """

    def _open(self):  # type: ignore[override]
        Path(self.baseFilename).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        stream = open(
            self.baseFilename, self.mode, encoding=self.encoding,
            errors=self.errors, opener=_open_owner_only,
        )
        # Logs an older version created at the umask's mode. Windows has no
        # owner-only mode bits to set.
        if os.name == "posix":
            os.fchmod(stream.fileno(), 0o600)
            for n in range(1, self.backupCount + 1):
                with contextlib.suppress(OSError):
                    os.chmod(f"{self.baseFilename}.{n}", 0o600)
        return stream


def setup_logging(log_dir: Path, debug: bool = False) -> logging.Logger:
    """Setup logging with file and optional console output.

    The log directory is *not* created eagerly; it materializes on the first
    log record actually written, via ``_LazyDirRotatingFileHandler``.

    Args:
        log_dir: Directory to store log files.
        debug: Enable debug logging to console.

    Returns:
        Configured logger instance.
    """
    logger = logging.getLogger("ccswap")
    logger.setLevel(logging.DEBUG if debug else logging.INFO)

    # Clear any existing handlers
    logger.handlers.clear()

    # File handler - opens lazily so the dir is only created when something
    # is actually logged.
    log_file = log_dir / "claude-swap.log"
    file_handler = _LazyDirRotatingFileHandler(
        log_file,
        maxBytes=1024 * 1024,  # 1MB
        backupCount=3,
        delay=True,
    )
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(
        logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
    )
    logger.addHandler(file_handler)

    # Console handler for debug mode
    if debug:
        console_handler = logging.StreamHandler()
        console_handler.setLevel(logging.DEBUG)
        console_handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
        logger.addHandler(console_handler)

    return logger


def log_switch(log_dir: Path, provider: str, source: object, target: object) -> None:
    """Record a Codex or Antigravity switch in the shared switch log.

    Claude's switcher writes "Switched from account X to Y"; these lines name
    the provider so readers that only want Claude (the menu bar) skip them.
    """
    logger = logging.getLogger("ccswap")
    log_file = os.path.abspath(Path(log_dir) / "claude-swap.log")
    # A provider-only process (`ccswap codex switch`) has no handler yet; one
    # set up for another root must not receive this line either.
    if not any(getattr(h, "baseFilename", None) == log_file for h in logger.handlers):
        setup_logging(log_dir)
    logger.info(f"Switched {provider} from account {source or '?'} to {target}")


@dataclass(frozen=True)
class RecentSwitch:
    at: float  # local epoch seconds
    provider: str
    source: str
    target: str


# Claude's switcher logs "Switched from account X to Y"; Codex and
# Antigravity log "Switched codex|agy from account X to Y" (X is "?" when the
# previous login wasn't a saved account).
_SWITCH_RE = re.compile(r"Switched (?:(codex|agy) )?from account (\S+) to (\d+)")


def recent_switches(log_path: Path, limit: int | None = 5) -> list[RecentSwitch]:
    """The newest switches in the switch log for every provider, newest first.
    The log records no reason."""
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        m = _SWITCH_RE.search(line)
        if not m:
            continue
        try:
            at = datetime.strptime(line.split(" - ", 1)[0].strip()[:16], "%Y-%m-%d %H:%M").timestamp()
        except ValueError:
            continue
        out.append(RecentSwitch(at, m.group(1) or "claude", m.group(2), m.group(3)))
    return out[::-1][:limit]
