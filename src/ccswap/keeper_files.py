"""Keep instruction files (CLAUDE.md, AGENTS.md) the same on every machine.

The keeper stores one copy of each shared file. A machine sends its text with
the hash both sides last agreed on, which tells an edit made here from an edit
made elsewhere: whichever side still matches that hash takes the other's text.
When both moved, nothing is written and the user picks a side.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import time
from pathlib import Path
from typing import Any

from ccswap.exceptions import ClaudeSwitchError
from ccswap.fsutil import atomic_write_text
from ccswap.keeper import KeeperError, call_keeper, client_config, client_lock, keeper_root, save_client
from ccswap.locking import FileLock

DEFAULT_FILES = (".claude/CLAUDE.md", ".codex/AGENTS.md")
_MAX_BYTES = 1_000_000
_PART = re.compile(r"[A-Za-z0-9._-]+\Z")


def check_path(path: str) -> str:
    """A shared file is Markdown under the home directory, named relative to it.

    Markdown only: a shared shell profile or SSH config would let one machine
    run code on every other.
    """
    parts = path.split("/")
    if not path.endswith(".md") or any(p in (".", "..") or not _PART.match(p) for p in parts):
        raise KeeperError(f"{path!r} is not a Markdown file under your home directory")
    return path


def from_argument(argument: str) -> str:
    """A path as typed, where the shell has usually expanded ``~`` already."""
    path = Path(argument).expanduser()
    if path.is_absolute() and path.is_relative_to(Path.home()):
        path = path.relative_to(Path.home())
    return check_path(path.as_posix())


def _digest(text: str | None) -> str | None:
    return None if text is None else hashlib.sha256(text.encode()).hexdigest()


def _read(path: Path) -> str | None:
    try:
        # Bytes, not read_text: newline translation would change the hash.
        return path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        raise KeeperError(f"{path} is not readable text") from exc


def exchange(request: object) -> dict[str, Any]:
    """The keeper's side: reconcile each file and answer with the kept text."""
    if not isinstance(request, dict):
        raise KeeperError("the request was not a set of files")
    answer: dict[str, Any] = {}
    keeper_root().mkdir(mode=0o700, parents=True, exist_ok=True)
    with FileLock(keeper_root() / ".files.lock", timeout=30):
        for path, item in request.items():
            stored_at = keeper_root() / "files" / check_path(path)
            theirs, base = item.get("text"), item.get("base")
            if theirs is not None and (not isinstance(theirs, str) or len(theirs.encode()) > _MAX_BYTES):
                raise KeeperError(f"{path} is too large to share")
            kept = _read(stored_at)
            if theirs is not None and theirs != kept:
                keeper_changed = kept is not None and base != _digest(kept)
                conflict = keeper_changed and base != _digest(theirs)
                if not keeper_changed or (conflict and item.get("force")):
                    stored_at.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    if kept is not None:
                        atomic_write_text(stored_at.with_name(stored_at.name + ".previous"), kept)
                    atomic_write_text(stored_at, theirs)
                    kept = theirs
                elif conflict:
                    answer[path] = {"conflict": True, "text": kept}
                    continue
            answer[path] = {"text": kept}
    return answer


def _take(target: Path, before: str | None, text: str, keep_copy: bool) -> None:
    if _read(target) != before:
        raise KeeperError("it changed during the sync; run it again")
    mode = 0o600
    if before is not None:
        mode = target.stat().st_mode & 0o777
        if keep_copy:
            shutil.copy2(target, target.with_name(
                f"{target.name}.before-keeper-{time.strftime('%Y%m%d-%H%M%S')}"))
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(target, text, mode=mode)


def sync_files(use: str | None = None) -> tuple[list[str], list[str]]:
    """Exchange every shared file. ``use`` settles conflicts: "mine" or "keeper"."""
    done: list[str] = []
    problems: list[str] = []
    with client_lock():
        config = client_config() or {}
        bases = config.get("files") or {}
        request, local = {}, {}
        for path, base in bases.items():
            try:
                local[path] = _read(Path.home() / check_path(path))
            except ClaudeSwitchError as exc:
                problems.append(str(exc))
                continue
            request[path] = {"text": local[path], "base": base,
                             "force": use == "mine" and _digest(local[path]) != base}
        if not request:
            return done, problems
        if config["host"] == "local":
            answer = exchange(request)
        else:
            answer = call_keeper(config["host"], ["exchange-files"], json.dumps(request))
        for path, before in local.items():
            got = answer.get(path)
            text = got.get("text") if isinstance(got, dict) else None
            if text is None:
                if before is not None:
                    problems.append(f"{path}: the keeper did not answer for it")
                continue
            if not isinstance(text, str):
                problems.append(f"{path}: the keeper's answer was not text")
                continue
            conflict = bool(got.get("conflict"))
            if conflict and use not in ("keeper", "theirs"):
                problems.append(f"{path}: changed both here and on the keeper; run `ccswap keeper sync "
                                "--use mine` or `--use keeper`")
                continue
            if text != before:
                try:
                    _take(Path.home() / path, before, text, keep_copy=conflict)
                except (ClaudeSwitchError, OSError) as exc:
                    problems.append(f"{path}: {exc}")
                    continue
                done.append(f"{path}: updated from the keeper")
            elif bases[path] != _digest(text):
                done.append(f"{path}: shared with the keeper")
            bases[path] = _digest(text)
        save_client(config)
    return done, problems
