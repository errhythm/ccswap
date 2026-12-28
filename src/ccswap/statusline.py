"""``ccswap statusline``: a Claude Code ``statusLine`` command in ccswap's theme.

Claude Code pipes a JSON session snapshot to stdin and prints whatever we
write. Everything here is a local file read: no network, no keychain, no
account switcher. The ccswap half (active account, best other account, usage
fallback) comes from ``sequence.json`` + the ``cache/usage.json`` table the
collectors already keep warm.

Fields used (https://code.claude.com/docs/en/statusline): ``model.display_name``,
``workspace.current_dir`` / ``cwd``, ``context_window.{context_window_size,
current_usage}``, ``cost.total_duration_ms``, ``effort.level``,
``rate_limits.{five_hour,seven_day}.{used_percentage,resets_at}``.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from ccswap import oauth, pace, paths
from ccswap.fsutil import read_json_dict
from ccswap.locking import FileLock
from ccswap.masking import present_alias, present_email
from ccswap.quota_display import QuotaDisplay
from ccswap.settings import atomic_write_json, load_settings, load_ui_settings
from ccswap.usage_store import LIVE_WINDOWS, STALE_OK_S, UsageEntry, UsageStore

# Palette: tui/theme.py (hex constants copied; that module imports textual,
# which a statusline must never pay for). Keep in sync with it.
WARN_PCT = 70.0
CRIT_PCT = 90.0


@dataclass(frozen=True)
class _Palette:
    accent: str
    fg: str
    muted: str
    ok: str
    warn: str
    crit: str
    track: str

    def severity(self, pct: float) -> str:
        if pct >= CRIT_PCT:
            return self.crit
        if pct >= WARN_PCT:
            return self.warn
        return self.ok


DARK = _Palette("#d7875f", "#e8e4de", "#8a8a8a", "#87af87", "#d7af5f", "#d75f5f", "#3a3a3a")
LIGHT = _Palette("#954c2a", "#2b2723", "#635d55", "#3d6b3d", "#795911", "#ad3128", "#cec7ba")

# Bar glyphs: tui/widgets.py (_BAR_FILLED / _BAR_HALF / _BAR_EMPTY).
_FILLED, _HALF, _EMPTY = "━", "╸", "─"
_BAR_WIDTH = 10
_RESET = "\033[0m"


def _c(hex_color: str, text: str, dim: bool = False) -> str:
    r, g, b = (int(hex_color[i : i + 2], 16) for i in (1, 3, 5))
    return f"\033[{'2;' if dim else ''}38;2;{r};{g};{b}m{text}{_RESET}"


def _bar(pct: float, p: _Palette, mode: QuotaDisplay = QuotaDisplay(), dim: bool = False) -> str:
    cells = min(max(mode.percent(pct), 0.0), 100.0) / 100.0 * _BAR_WIDTH
    full = int(cells)
    half = (cells - full) >= 0.5 and full < _BAR_WIDTH
    color = p.severity(pct)
    out = _c(color, _FILLED * full + (_HALF if half else ""), dim)
    rest = _BAR_WIDTH - full - (1 if half else 0)
    return out + _c(p.track, _EMPTY * rest)


_ANSI = re.compile(r"\033\[[0-9;]*m")


def _width(text: str) -> int:
    """Terminal columns of colored text: escapes take none, emoji and wide characters two."""
    cols = 0
    for ch in _ANSI.sub("", text):
        if unicodedata.category(ch) in ("Mn", "Me", "Cf"):
            continue  # combining marks, the emoji variation selector, joiners: no column of their own
        o = ord(ch)
        wide = unicodedata.east_asian_width(ch) in "WF" or 0x2300 <= o <= 0x23FF or 0x2600 <= o <= 0x27BF
        cols += 2 if wide else 1
    return cols


def _columns() -> int | None:
    """Columns Claude Code leaves a line: ``COLUMNS`` minus its 4-column margin."""
    # shortcut: ignores statusLine.padding (default 0); read it from settings if users set it.
    try:
        return int(os.environ["COLUMNS"]) - 4
    except (KeyError, ValueError):
        return None


def _fit(sep: str, keep: list[str], optional: list[str], limit: int | None) -> str:
    """``keep + optional`` joined by ``sep``, dropping optional parts from the end
    until the line fits ``limit`` columns. Claude Code cuts wider lines with ``…``."""
    parts = keep + optional
    while limit is not None and len(parts) > len(keep) and _width(sep.join(parts)) > limit:
        parts.pop()
    return sep.join(parts)


def _num(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _epoch(value: object) -> float | None:
    """Unix seconds from an epoch number or an ISO-8601 string."""
    n = _num(value)
    if n is not None:
        return n or None
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def _clock(epoch: float, with_date: bool) -> str:
    # Hand-formatted: the strftime no-padding flags are POSIX-only (ValueError on Windows).
    dt = datetime.fromtimestamp(epoch)
    text = f"{dt.hour % 12 or 12}:{dt.minute:02d}{'am' if dt.hour < 12 else 'pm'}"
    return f"{dt.strftime('%b').lower()} {dt.day}, {text}" if with_date else text


def _git(cwd: str) -> tuple[str, bool] | None:
    """``(branch, dirty)`` from one short-timeout ``git status``; None on any failure."""
    try:
        out = subprocess.run(
            ["git", "-C", cwd, "--no-optional-locks", "status", "--porcelain=v1", "-b"],
            capture_output=True, text=True, timeout=1.0, check=True,
        ).stdout.splitlines()
    except (OSError, subprocess.SubprocessError):
        return None
    if not out or not out[0].startswith("## "):
        return None
    branch = out[0][3:].split("...")[0]
    if branch.startswith("No commits yet on "):
        branch = branch[len("No commits yet on "):]
    elif branch.startswith("HEAD (no branch)"):
        branch = "HEAD"
    return branch, len(out) > 1


def _duration(ms: object) -> str | None:
    n = _num(ms)
    if n is None or n <= 0:
        return None
    s = int(n // 1000)
    if s >= 3600:
        return f"{s // 3600}h{s % 3600 // 60}m"
    return f"{s // 60}m" if s >= 60 else f"{s}s"


def _effort(data: dict) -> str:
    level = (data.get("effort") or {}).get("level")
    if not isinstance(level, str) or not level:
        settings = read_json_dict(paths.get_claude_config_home() / "settings.json")
        level = settings.get("effortLevel")
    return level if isinstance(level, str) and level else "default"


@dataclass
class _Account:
    num: str
    label: str
    usage: dict | None  # cached last-good usage dict
    entry: UsageEntry | None = None


def _session_login() -> list[str]:
    """``[email, organizationUuid]`` this session runs on: ``oauthAccount`` in
    the config it reads, a ``ccswap run`` profile included."""
    account = read_json_dict(paths.get_global_config_path()).get("oauthAccount")
    account = account if isinstance(account, dict) else {}
    return [account.get("emailAddress") or "", account.get("organizationUuid") or ""]


def _accounts(
    backup_root: Path, mask: bool = False, login: list[str] | None = None,
) -> tuple[_Account | None, _Account | None]:
    """``(active, best other)`` from sequence.json + the cached usage table.

    The active slot is the saved one matching the session's ``login``, which a
    ``ccswap run`` profile can make differ from ccswap's active slot; a login
    that matches no slot leaves none active. Without a login (an API key, or
    no config yet) it is the slot ccswap last recorded. Resolving the login
    from credentials would read the keychain, which a statusline must not.
    """
    seq = read_json_dict(backup_root / "sequence.json")
    recs = seq.get("accounts")
    if not isinstance(recs, dict):
        return None, None
    identities = {
        str(n): (recs[str(n)].get("email", ""), recs[str(n)].get("organizationUuid", "") or "")
        for n in seq.get("sequence", ())
        if isinstance(recs.get(str(n)), dict)
    }
    entries = UsageStore(backup_root / "cache").entries(identities)
    active_num: str | None = str(seq.get("activeAccountNumber"))
    if login and login[0]:
        active_num = next((n for n, ident in identities.items() if list(ident) == login), None)
    threshold = load_settings(backup_root).threshold
    active = best = best_rank = None
    for num in identities:
        rec = recs[num]
        entry = entries[num]
        usage = entry.last_good
        alias = present_alias(rec.get("alias") or "", mask=mask)
        label = alias or present_email(rec.get("email") or "", mask=mask)
        acct = _Account(num, label, usage, entry)
        if num == active_num:
            active = acct
        elif not rec.get("disabled") and usage:
            pct = _worst_pct(usage)
            if pct is None:
                continue
            # Match auto-switch: use a standby only when no regular account has room.
            rank = (pct >= threshold, bool(rec.get("standby")), pct)
            if best_rank is None or rank < best_rank:
                best, best_rank = acct, rank
    return active, best


def _worst_pct(usage: dict) -> float | None:
    pcts = [
        p for key in ("five_hour", "seven_day")
        if isinstance(usage.get(key), dict)
        and not oauth.window_reset_passed(usage[key])  # that figure belongs to a window that ended
        and (p := _num(usage[key].get("pct"))) is not None
    ]
    return max(pcts) if pcts else None


def _rate_line(
    label: str, pct: float, reset: float | None, with_date: bool, p: _Palette, mode: QuotaDisplay,
    *, stale: bool = False, ahead: bool = False,
) -> str:
    """One window's bar. ``stale`` dims a cached reading older than ``STALE_OK_S``,
    as the TUI does; ``ahead`` adds the TUI's weekly pace marker."""
    line = f"{_c(p.fg, label)} {_bar(pct, p, mode, stale)} {_c(p.severity(pct), mode.label(pct, width=3), stale)}"
    if ahead:
        line += f" {_c(p.warn, '(ahead)')}"
    if reset:
        line += f" {_c(p.muted, '⟳')} {_c(p.fg, _clock(reset, with_date))}"
    return line


def _measured_at(entry: UsageEntry | None, key: str) -> float | None:
    """When the shown figure for ``key`` was read: the status-line reading laid
    over the fetch for that window (``usage_store._overlay_live``), else the fetch."""
    if entry is None:
        return None
    live = entry.live or {}
    return _num(live.get("at")) if isinstance(live.get(key), dict) else entry.fetched_at


def _ahead(pct: float, reset: float | None, measured_at: float | None) -> bool:
    """Whether a weekly window is meaningfully ahead of pace (``pace.compute_pace``)."""
    if reset is None or pct >= 100:  # a maxed window is the switcher's job, as in the TUI
        return False
    window = {"pct": pct, "resets_at": datetime.fromtimestamp(reset, tz=UTC).isoformat()}
    result = pace.compute_pace(window, fetched_at=measured_at)
    return bool(result and result.ahead)


def _passed_line(label: str, reset: float, with_date: bool, p: _Palette) -> str:
    """A cached window whose reset has passed: no figure, since the stored one
    describes the window that ended (``oauth.window_reset_passed``)."""
    return (
        f"{_c(p.fg, label)} {_c(p.muted, '?')} "
        f"{_c(p.muted, 'reset')} {_c(p.fg, _clock(reset, with_date))}"
    )


def _spend_line(live: object, cached: object, p: _Palette) -> str | None:
    """Extra-usage bar: stdin ``rate_limits.spend_limit`` first, else the cached
    ``spend``. Returns None (line dropped) when the numbers aren't usable."""
    if isinstance(live, dict) and _num(live.get("used_percentage")) is not None:
        pct, used, limit = (_num(live.get(k)) for k in ("used_percentage", "used_usd", "limit_usd"))
        reset, sym = _epoch(live.get("resets_at")), "$"
    elif isinstance(cached, dict):
        pct, used, limit = (_num(cached.get(k)) for k in ("pct", "used", "limit"))
        reset = _epoch(cached.get("resets_at"))
        sym = "$" if cached.get("currency", "USD") == "USD" else ""
    else:
        return None
    if pct is None:
        if isinstance(cached, dict) and cached.get("unlimited") and used is not None:
            line = f"{_c(p.fg, 'xtra')} {_c(p.severity(100 if used > 0 else 0), f'{sym}{used:.2f}')} {_c(p.muted, '(unlimited)')}"
            if reset:
                line += f" {_c(p.muted, '⟳')} {_c(p.fg, _clock(reset, True))}"
            return line
        return None
    line = f"{_c(p.fg, 'xtra')} {_bar(pct, p)} "
    if used is None or limit is None:
        # Claude Code omits the amounts for its first few minutes.
        line += _c(p.severity(pct), f"{pct:3.0f}%")
    else:
        line += (
            f"{_c(p.severity(pct), f'{sym}{used:.2f}')}"
            f"{_c(p.muted, '/')}{_c(p.fg, f'{sym}{limit:.2f}')}"
        )
    if reset:
        line += f" {_c(p.muted, '⟳')} {_c(p.fg, _clock(reset, True))}"
    return line


def render(
    data: dict, p: _Palette = DARK, backup_root: Path | None = None, mask: bool = False,
    mode: QuotaDisplay = QuotaDisplay(),
) -> str:
    """The full statusline text for one stdin snapshot."""
    sep = f" {_c(p.muted, '│')} "
    model = (data.get("model") or {}).get("display_name") or "Claude"

    ctx = data.get("context_window") or {}
    # Claude Code's own figure (against the auto-compact window since 2.1.336),
    # so the two indicators agree; the full-window sum only when it is absent.
    ctx_used = _num(ctx.get("used_percentage"))
    if ctx_used is None:
        size = _num(ctx.get("context_window_size")) or 200000
        cur = ctx.get("current_usage") or {}
        used = sum(
            _num(cur.get(k)) or 0.0
            for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
        )
        ctx_used = used * 100 / size
    ctx_pct = int(ctx_used)

    cwd = (data.get("workspace") or {}).get("current_dir") or data.get("cwd") or os.getcwd()
    where = _c(p.fg, os.path.basename(cwd.rstrip("/")) or cwd)
    git = _git(cwd)
    if git:
        branch, dirty = git
        where += " " + _c(p.ok, "(" + branch) + (_c(p.crit, "*") if dirty else "") + _c(p.ok, ")")

    limit = _columns()
    # Too narrow: effort goes first, then the session time.
    extra = []
    if dur := _duration((data.get("cost") or {}).get("total_duration_ms")):
        extra.append(_c(p.muted, "⏱ ") + _c(p.fg, dur))
    effort = _effort(data)
    extra.append(_c(p.accent if effort in ("high", "xhigh", "max") else p.muted, f"◑ {effort}"))
    keep = [_c(p.accent, model), _c(p.severity(ctx_pct), f"✍️ {ctx_pct}%"), where]
    lines = [_fit(sep, keep, extra, limit)]

    active, best = _accounts(backup_root or paths.get_backup_root(), mask, _session_login())
    keep = [_c(p.accent, f"#{active.num}") + " " + _c(p.fg, active.label)] if active else []
    extra = []
    if best and (pct := _worst_pct(best.usage or {})) is not None:
        extra.append(
            _c(p.muted, "next: ") + _c(p.fg, f"#{best.num}") + " " + _c(p.severity(pct), mode.label(pct))
        )
    if line := _fit(sep, keep, extra, limit):
        lines.append(line)

    # Rate windows: Claude Code's own numbers first, the cached ones per missing window.
    cached = (active.usage if active else None) or {}
    rates = data.get("rate_limits") or {}
    bars = []
    for label, key, with_date in (("5h", "five_hour", False), ("7d", "seven_day", True)):
        live = rates.get(key) or {}
        pct, reset = _num(live.get("used_percentage")), _epoch(live.get("resets_at"))
        measured_at, stale = time.time(), False
        if pct is None:
            win = cached.get(key) or {}
            pct, reset = _num(win.get("pct")), _epoch(win.get("resets_at"))
            if pct is not None and reset and oauth.window_reset_passed(win):
                bars.append(_passed_line(label, reset, True, p))
                continue
            measured_at = _measured_at(active.entry if active else None, key)
            stale = measured_at is not None and time.time() - measured_at > STALE_OK_S
        if pct is not None:
            # Pace is weekly only: a 5h window starts "ahead" almost by definition (issue #125).
            ahead = key == "seven_day" and _ahead(pct, reset, measured_at)
            bars.append(_rate_line(label, pct, reset, with_date, p, mode, stale=stale, ahead=ahead))
    if line := _spend_line(rates.get("spend_limit"), cached.get("spend"), p):
        bars.append(line)
    # No spacer line: Claude Code drops blank lines from the output.
    return "\n".join(lines + bars)


SEEN_FILE = "statusline.json"
SEEN_MAX = 32  # sessions remembered; a forgotten one just starts a new baseline
SWITCH_SETTLE_S = 120.0  # past Claude Code's ~30 s Keychain cache after a switch
# Fetched resets jitter by under a second; two accounts' 5h resets were seen
# 10 minutes apart, so this must stay well under that.
RESET_MATCH_S = 120.0


def ingest(data: dict, backup_root: Path) -> bool:
    """Pass the 5h/7d numbers Claude Code gave this status line to the usage
    cache, so ``auto``, ``list`` and the menu bar see them without a request.

    The JSON names no account, so a reading counts only when both hold:
    - the session's own login (``oauthAccount`` in the config it runs on,
      a ``ccswap run`` profile included) is a saved slot, the same one as at
      this session's previous render;
    - a window's figures changed since that render, i.e. a reply came in.
    A switch between a reply and its render changes the login, and figures
    that a switch leaves on screen don't change, so neither is credited to
    the new account. A session's first render is only a baseline.
    """
    at = time.time()  # the reading's age; a fetch saved after this is newer
    rates = data.get("rate_limits")
    session = data.get("session_id")
    if not isinstance(rates, dict) or not isinstance(session, str) or not session:
        return False
    raw: dict = {}
    for key in LIVE_WINDOWS:
        win = rates.get(key)
        pct = _num(win.get("used_percentage")) if isinstance(win, dict) else None
        if pct is None:
            continue
        raw[key] = {"utilization": pct}
        if reset := _epoch(win.get("resets_at")):
            raw[key]["resets_at"] = datetime.fromtimestamp(reset, tz=UTC).isoformat()
    if not raw:
        return False

    cache = backup_root / "cache"
    lock = FileLock(cache / ".statusline.lock", timeout=0.2)
    if not cache.is_dir() or not lock.acquire():
        return False
    try:
        seen = read_json_dict(cache / SEEN_FILE)
        prev = seen.pop(session, None)
        if isinstance(prev, dict) and prev.get("v") == raw:
            seen[session] = prev
            return False  # nothing new; and don't rewrite the file on every render
        who = _session_login()
        seen[session] = {"v": raw, "who": who}
        for old in list(seen)[:-SEEN_MAX]:
            del seen[old]
        atomic_write_json(cache / SEEN_FILE, seen)
    finally:
        lock.release()

    if not isinstance(prev, dict) or prev.get("who") != who or not who[0]:
        return False
    changed = {k: v for k, v in raw.items() if (prev.get("v") or {}).get(k) != v}
    seq = read_json_dict(backup_root / "sequence.json")
    recs = seq.get("accounts") if isinstance(seq.get("accounts"), dict) else {}
    slots = [
        str(n) for n, rec in recs.items()
        if isinstance(rec, dict)
        and [rec.get("email") or "", rec.get("organizationUuid") or ""] == who
    ]
    if len(slots) != 1 or not changed:
        return False
    # Claude Code can keep the old token for a while after a switch, so the
    # config's login alone doesn't prove whose figures these are.
    switched = _epoch(seq.get("lastSwitchAt"))
    if switched is not None and time.time() - switched < SWITCH_SETTLE_S:
        return False
    store = UsageStore(cache)
    identity = (who[0], who[1])
    if not _same_windows(raw, store.entries({slots[0]: identity})[slots[0]].fetched_last_good):
        return False
    usage = oauth.build_usage_result(changed) or {}
    return store.observe(slots[0], identity, usage, at=at)


def _same_windows(raw: dict, fetched: dict | None) -> bool:
    """Whether the reading's windows reset when the slot's fetched ones do.

    Accounts' windows reset at their own times, so a match on at least one
    window still open, and no mismatch, ties the reading to that account.
    """
    matched = False
    for key, win in raw.items():
        known = (fetched or {}).get(key)
        if not isinstance(known, dict) or oauth.window_reset_passed(known):
            continue  # nothing to compare, or a new window began since the fetch
        a, b = _epoch(win.get("resets_at")), _epoch(known.get("resets_at"))
        if a is None or b is None:
            continue
        if abs(a - b) > RESET_MATCH_S:
            return False
        matched = True
    return matched


def main() -> int:
    """Entry point for ``ccswap statusline``. Never raises, always exits 0."""
    raw = ""
    data: dict = {}
    try:
        raw = sys.stdin.read()
        if not raw.strip():
            raise ValueError("empty stdin")
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError("stdin is not a JSON object")
        data = parsed
        ui = load_ui_settings(paths.get_backup_root())
        # `auto` can't probe the terminal from a pipe: default to dark.
        text = render(data, LIGHT if ui.theme == "light" else DARK, mask=ui.mask, mode=ui.effective_quota_display)
    except Exception:
        model = (data.get("model") or {}) if isinstance(data, dict) else {}
        name = model.get("display_name") if isinstance(model, dict) else None
        text = name if isinstance(name, str) and name else "Claude"
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    print(text, end="", flush=True)
    try:
        ingest(data, paths.get_backup_root())
    except Exception:
        pass  # the cache is a bonus; the status line is already printed
    return 0
