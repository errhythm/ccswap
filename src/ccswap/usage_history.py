"""Local usage history: one JSON Lines row per new quota reading.

``record`` is called wherever a provider's usage store keeps a new good
reading. Rows go to ``history/usage-YYYY-MM.jsonl`` under that provider's
backup dir (Claude: the backup root, Codex: ``codex/``, agy: ``agy/``). A row
holds the slot number and a stable id that is not an email, never a token.
It is written only when the windows changed since that account's last row,
plus a heartbeat every ``HEARTBEAT_S`` so "held steady" differs from "nobody
checked". ``prev`` is the time of the account's previous check, which dates
the use behind a change. Recording never raises into the caller.

``read_rows`` and ``project`` back ``ccswap history``. The idea comes from
realiti4/claude-swap#537 (MIT); this is a fresh implementation.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

from ccswap.pace import _resets_at_ts
from ccswap.quota_display import QuotaDisplay

_logger = logging.getLogger("ccswap")

HEARTBEAT_S = 6 * 3600
_TAIL_BYTES = 128 * 1024
_FILE_RE = re.compile(r"usage-(\d{4})-(\d{2})\.jsonl")
_WINDOW_LABELS = (("five_hour", "5h"), ("seven_day", "7d"), ("weekly", "7d"))
SPARK = "▁▂▃▄▅▆▇█"


def hashed_id(value: str) -> str:
    """Stable id for an account that has no uuid of its own. Not an email."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def stable_id(value: object) -> str:
    """``value`` when it is a usable non-email id, else its hash."""
    text = value if isinstance(value, str) else ""
    return hashed_id(text) if not text or "@" in text else text


def _minute(resets_at: object) -> object:
    """``resets_at`` rounded to the minute: the endpoint jitters it by fractions of a second."""
    ts = _resets_at_ts(resets_at) if isinstance(resets_at, str) else None
    if ts is None:
        return resets_at
    return datetime.fromtimestamp(round(ts / 60) * 60, timezone.utc).isoformat()


# Same tolerance as statusline.RESET_MATCH_S: resets this close are one window.
RESET_MATCH_S = 120.0


def _same_reset(a: object, b: object) -> bool:
    """Whether two ``resets_at`` values name the same window, despite jitter."""
    if a == b:
        return True
    ta = _resets_at_ts(a) if isinstance(a, str) else None
    tb = _resets_at_ts(b) if isinstance(b, str) else None
    return ta is not None and tb is not None and abs(ta - tb) <= RESET_MATCH_S


def _windows(provider: str, usage: dict) -> dict[str, dict]:
    """Label -> ``{"pct", "resets_at"}`` for the 5h and weekly windows only."""
    found: dict[str, dict] = {}

    def add(label: str, window: object) -> None:
        pct = window.get("pct") if isinstance(window, dict) else None
        if isinstance(pct, (int, float)) and not isinstance(pct, bool):
            found[label] = {"pct": pct, "resets_at": _minute(window.get("resets_at"))}

    if provider == "agy":
        for window in usage.get("scoped") or []:
            if isinstance(window, dict) and window.get("window") in ("weekly", "5h"):
                label = "7d" if window["window"] == "weekly" else "5h"
                add(f"{window.get('group') or window.get('name')} {label}", window)
    else:
        for key, label in _WINDOW_LABELS:
            add(label, usage.get(key))
    return found


def _month_file(now: float) -> str:
    return f"usage-{datetime.fromtimestamp(now, timezone.utc):%Y-%m}.jsonl"


def _last_row(path: Path, provider: str, number: int, ident: str) -> dict | None:
    try:
        with path.open("rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            stream.seek(max(0, size - _TAIL_BYTES))
            lines = stream.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        try:
            row = json.loads(line)
        except ValueError:
            continue  # includes the partial first line of a tail read
        if (isinstance(row, dict) and row.get("provider") == provider
                and row.get("account") == number and row.get("id") == ident):
            return row
    return None


def _prune(directory: Path, now: float, retention_days: int) -> None:
    for path in directory.iterdir():
        match = _FILE_RE.fullmatch(path.name)
        if match is None:
            continue
        year, month = int(match[1]), int(match[2])
        end = datetime(year + month // 12, month % 12 + 1, 1, tzinfo=timezone.utc)
        if end.timestamp() < now - retention_days * 86400:
            path.unlink(missing_ok=True)


def record(
    provider_dir: Path, provider: str, number: str | int, ident: str, usage: object,
    now: float | None = None, previous_check: float | None = None,
) -> bool:
    """Append a row if the windows changed or the heartbeat is due.

    ``ident`` is the stable account id (see ``stable_id``). Returns whether a
    row was written. Any failure is logged at debug and swallowed.
    """
    try:
        from ccswap.settings import load_history_settings

        root = provider_dir if provider == "claude" else provider_dir.parent
        settings = load_history_settings(root)
        windows = _windows(provider, usage) if isinstance(usage, dict) else {}
        if not settings.enabled or not windows:
            return False
        now = time.time() if now is None else now
        number = int(number)
        directory = provider_dir / "history"
        directory.mkdir(mode=0o700, exist_ok=True)
        path = directory / _month_file(now)
        last = _last_row(path, provider, number, ident)
        if last is not None and isinstance(last.get("windows"), dict):
            # Keep the stored reset when the new one is the same window, jittered
            # across a minute boundary, so it neither counts as a change nor splits a cycle.
            for label, window in windows.items():
                before = last["windows"].get(label)
                if isinstance(before, dict) and _same_reset(
                        before.get("resets_at"), window["resets_at"]):
                    window["resets_at"] = before.get("resets_at")
        if (last is not None and last.get("windows") == windows
                and now - float(last.get("t") or 0) < HEARTBEAT_S):
            return False
        row = {"t": now, "provider": provider, "account": number, "id": ident,
               "prev": previous_check, "windows": windows}
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as out:
            out.write(json.dumps(row, separators=(",", ":"), allow_nan=False) + "\n")
        _prune(directory, now, settings.retention_days)
        return True
    except Exception as exc:  # a side record must never break usage collection
        _logger.debug("usage history not recorded: %r", exc)
        return False


# -- reading and projecting (ccswap history) ---------------------------------


def history_dirs(root: Path, provider: str = "all") -> list[tuple[str, Path]]:
    """``(provider, history dir)`` for the chosen provider(s) under backup ``root``."""
    dirs = {"claude": root / "history", "codex": root / "codex" / "history",
            "agy": root / "agy" / "history"}
    return [(name, path) for name, path in dirs.items() if provider in ("all", name)]


def read_rows(root: Path, provider: str, since: float) -> list[dict]:
    """Rows with ``t >= since``, oldest first. Unreadable files and lines are skipped."""
    rows: list[dict] = []
    for _name, directory in history_dirs(root, provider):
        try:
            paths = sorted(p for p in directory.iterdir() if _FILE_RE.fullmatch(p.name))
        except OSError:
            continue
        for path in paths:
            try:
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for line in lines:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if (isinstance(row, dict) and isinstance(row.get("t"), (int, float))
                        and isinstance(row.get("windows"), dict) and row["t"] >= since):
                    rows.append(row)
    rows.sort(key=lambda r: r["t"])
    return rows


def project(rows: list[dict], now: float) -> list[dict]:
    """Per account and weekly window: latest reading and when it hits 100%.

    The burn rate is the average over the readings of the current weekly cycle
    (same ``resets_at`` as the latest one) inside ``rows``, so a reset never
    reads as negative use. It needs two readings at least an hour apart.
    """
    series: dict[tuple, list[tuple[float, float, str | None, object]]] = {}
    for row in rows:
        for label, window in row["windows"].items():
            pct = window.get("pct") if isinstance(window, dict) else None
            if label.endswith("7d") and isinstance(pct, (int, float)):
                # Keyed by account id, not slot, so a moved account keeps one series.
                who = row.get("id") or ("slot", row.get("account"))
                key = (row.get("provider"), who, label)
                series.setdefault(key, []).append(
                    (row["t"], pct, window.get("resets_at"), row.get("account")))
    result = []
    for (provider, who, label), points in sorted(series.items(), key=str):
        points.sort(key=lambda p: p[0])
        t_last, pct_last, resets_at, account = points[-1]
        ident = who if isinstance(who, str) else None
        cycle = [p for p in points if _same_reset(p[2], resets_at)]
        span = cycle[-1][0] - cycle[0][0]
        rate = (cycle[-1][1] - cycle[0][1]) / (span / 86400) if span >= 3600 else None
        reset_ts = _resets_at_ts(resets_at)
        if pct_last >= 100:  # already full: when this cycle first reached it
            hits = next(t for t, pct, _, _ in cycle if pct >= 100)
        elif rate and rate > 0:
            hits = t_last + (100 - pct_last) / rate * 86400
        else:
            hits = None
        result.append({
            "provider": provider, "account": account, "id": ident, "window": label,
            "pct": pct_last, "readingAt": t_last, "resetsAt": resets_at,
            "ratePctPerDay": rate, "hitsFullAt": hits,
            "hitsBeforeReset": None if hits is None or reset_ts is None else hits < reset_ts,
            "points": [[t, pct] for t, pct, _, _ in points],
        })
    return result


def _span(seconds: float) -> str:
    seconds = max(0, int(seconds))
    days, rest = divmod(seconds, 86400)
    hours = rest // 3600
    return f"{days}d {hours}h" if days else f"{hours}h {rest % 3600 // 60}m"


def sparkline(points: list[list[float]], start: float, end: float, width: int = 28) -> str:
    """One char per time bucket: the last reading in it, carried forward when empty."""
    cells = [" "] * width
    step = (end - start) / width
    for t, pct in points:
        index = min(width - 1, max(0, int((t - start) / step)))
        cells[index] = SPARK[min(7, max(0, int(pct / 100 * 8)))]
    last = " "
    for i, cell in enumerate(cells):
        last = cells[i] = cell if cell != " " else last
    return "".join(cells)


def render(projections: list[dict], days: int, now: float, mode: QuotaDisplay = QuotaDisplay.USED) -> str:
    if not projections:
        return "No usage history yet. Readings are recorded as usage is fetched."
    start = now - days * 86400
    lines = [f"Weekly usage, last {days} day(s)"]
    for p in projections:
        who = f"{p['provider']} #{p['account']}" + (
            "" if p["window"] == "7d" else f" {p['window'][:-3]}")
        reset_ts = _resets_at_ts(p["resetsAt"])
        reset = ("reset unknown" if reset_ts is None
                 else f"resets in {_span(reset_ts - now)}" if reset_ts > now else "reset passed")
        pace = (f"{p['ratePctPerDay']:.1f}%/day, "
                if p["ratePctPerDay"] is not None and mode != QuotaDisplay.NONE else "")
        if p["pct"] >= 100:
            outlook = "full"
        elif p["ratePctPerDay"] is None:
            outlook = "no pace yet"
        elif p["hitsFullAt"] is None:
            outlook = f"{pace}not climbing"
        else:
            verdict = ("before the reset" if p["hitsBeforeReset"]
                       else "after the reset" if p["hitsBeforeReset"] is False else "")
            outlook = (f"{pace}full in "
                       f"{_span(p['hitsFullAt'] - now)} {verdict}").rstrip()
        reading = ""
        if mode != QuotaDisplay.NONE:
            points = [[t, mode.percent(pct)] for t, pct in p["points"]]
            reading = f"{sparkline(points, start, now)} {mode.label(p['pct'], width=5, number_format='.1f')}  "
        lines.append(f"  {who:<14} {reading}{reset}; {outlook}")
    return "\n".join(lines)
