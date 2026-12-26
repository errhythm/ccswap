"""``ccswap statusline``: local-only rendering, cache fallback, never crashes."""

import io
import json
import re
import subprocess
import sys
import time
from unittest.mock import patch

import pytest

from ccswap import cli, statusline
from ccswap.settings import set_setting

ANSI = re.compile(r"\x1b\[[0-9;]*m")
NOW = time.time()
SAMPLE = {
    "model": {"display_name": "Opus"},
    "cwd": "/nonexistent-dir",
    "context_window": {
        "context_window_size": 200000,
        "current_usage": {
            "input_tokens": 1000,
            "cache_creation_input_tokens": 20000,
            "cache_read_input_tokens": 60000,
        },
    },
    "cost": {"total_duration_ms": 4980000},
    "effort": {"level": "high"},
    "rate_limits": {
        "five_hour": {"used_percentage": 23.5, "resets_at": NOW + 3600},
        "seven_day": {"used_percentage": 95, "resets_at": NOW + 86400},
    },
}


@pytest.fixture
def backup(tmp_path, monkeypatch):
    """A backup root with two accounts, #2 active, usage cached for both."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.delenv("COLUMNS", raising=False)
    ident = {"organizationUuid": "o"}
    (tmp_path / "sequence.json").write_text(json.dumps({
        "activeAccountNumber": 2,
        "sequence": [1, 2],
        "accounts": {
            "1": {"email": "a@x.io", **ident},
            "2": {"email": "b@x.io", **ident},
        },
    }))
    (tmp_path / "cache").mkdir()
    row = lambda email, five, seven: {  # noqa: E731
        "email": email, "organizationUuid": "o", "fetchedAt": NOW,
        "lastGood": {
            "five_hour": {"pct": five, "resets_at": "2030-01-01T00:00:00+00:00"},
            "seven_day": {"pct": seven, "resets_at": "2030-01-02T00:00:00+00:00"},
            "spend": {"used": 5.0, "limit": 20.0, "pct": 25.0, "currency": "USD"},
        },
    }
    (tmp_path / "cache" / "usage.json").write_text(json.dumps({
        "schemaVersion": 2,
        "accounts": {"1": row("a@x.io", 12, 8), "2": row("b@x.io", 40, 60)},
    }))
    return tmp_path


def plain(s):
    return ANSI.sub("", s)


def test_render_dark_with_rate_limits(backup):
    out = statusline.render(SAMPLE, statusline.DARK, backup)
    text = plain(out)
    assert "Opus" in text and "40%" in text and "1h23m" in text and "high" in text
    assert "#2 b@x.io" in text and "next: #1 12%" in text
    assert re.search(r"5h .*  24%", text) and re.search(r"7d .*  95%", text)
    assert "38;2;215;135;95mOpus" in out  # dark accent on the model
    assert "38;2;215;95;95m" in out  # 95% weekly is critical
    assert "$5.00/$20.00" in text  # extra usage comes from the cache
    assert "" not in text.split("\n")  # Claude Code drops blank lines; print none


def test_cli_quota_override_and_saved_default(backup, capsys, monkeypatch):
    monkeypatch.setattr("ccswap.paths.get_backup_root", lambda: backup)

    def read(*flags):
        monkeypatch.setattr("sys.argv", ["ccswap", *flags, "statusline"])
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(SAMPLE)))
        with pytest.raises(SystemExit) as result:
            cli.main()
        assert result.value.code == 0
        return plain(capsys.readouterr().out)

    assert "5% left" in read("--remaining")
    assert "95%" in read()
    set_setting(backup, "ui.quotaDisplay", "remaining")
    assert "95%" in read("--used")
    remaining = read()
    assert "5% left" in remaining and "next: #1 88% left" in remaining
    assert "$5.00/$20.00" in remaining and "40%" in remaining
    set_setting(backup, "ui.quotaLabels", "both")
    assert read() == remaining
    assert "95% used" in read("--used")
    set_setting(backup, "ui.quotaLabels", "none")
    assert read() == remaining.replace(" left", "")
    assert "95%" in read("--used") and "95% used" not in read("--used")


def test_mask_hides_the_active_email(backup):
    text = plain(statusline.render(SAMPLE, statusline.DARK, backup, mask=True))
    assert "b@x.io" not in text
    assert "#2 •@•.io" in text


def test_render_light_uses_light_palette(backup):
    out = statusline.render(SAMPLE, statusline.LIGHT, backup)
    assert "38;2;149;76;42mOpus" in out and "215;135;95" not in out


def test_falls_back_to_cache_without_rate_limits(backup):
    data = {k: v for k, v in SAMPLE.items() if k != "rate_limits"}
    text = plain(statusline.render(data, statusline.DARK, backup))
    assert re.search(r"5h .*  40%", text) and re.search(r"7d .*  60%", text)


def test_context_uses_claude_codes_own_percentage(backup):
    data = {**SAMPLE, "context_window": {**SAMPLE["context_window"], "used_percentage": 57.9}}
    first = plain(statusline.render(data, statusline.DARK, backup)).splitlines()[0]
    assert "57%" in first and "40%" not in first
    # Older Claude Code without the field: our full-window sum.
    assert "40%" in plain(statusline.render(SAMPLE, statusline.DARK, backup)).splitlines()[0]


def test_next_is_a_standby_only_when_no_regular_account_has_room(backup):
    def next_label(regular_pct):
        cache["accounts"]["1"]["lastGood"]["five_hour"]["pct"] = regular_pct
        (backup / "cache" / "usage.json").write_text(json.dumps(cache))
        return re.search(r"next: (#\d)", plain(statusline.render(SAMPLE, statusline.DARK, backup)))[1]

    seq = json.loads((backup / "sequence.json").read_text())
    seq["sequence"].append(3)
    seq["accounts"]["3"] = {"email": "c@x.io", "organizationUuid": "o", "standby": True}
    (backup / "sequence.json").write_text(json.dumps(seq))
    cache = json.loads((backup / "cache" / "usage.json").read_text())
    cache["accounts"]["3"] = json.loads(json.dumps(cache["accounts"]["1"]))
    cache["accounts"]["3"]["email"] = "c@x.io"
    cache["accounts"]["3"]["lastGood"]["five_hour"]["pct"] = 0

    assert next_label(50) == "#1"
    assert next_label(95) == "#3"  # over the auto-switch threshold


def test_the_command_skips_the_heavy_imports():
    """Claude Code runs it on every render."""
    code = (
        "import sys; sys.argv = ['ccswap', 'statusline']\n"
        "from ccswap.__main__ import main\n"
        "try: main()\n"
        "except SystemExit: pass\n"
        "heavy = {'ccswap.cli', 'ccswap.switcher', 'ccswap.codex', 'textual', 'ssl', 'urllib.request'}\n"
        "print(sorted(heavy & set(sys.modules)), file=sys.stderr)"
    )
    done = subprocess.run([sys.executable, "-c", code], input="", capture_output=True, text=True, check=True)
    assert (done.stdout, done.stderr.strip()) == ("Claude", "[]")


def test_active_account_is_the_sessions_login(backup):
    """A ``ccswap run`` profile can run on another slot than ccswap's active one."""
    no_rates = {k: v for k, v in SAMPLE.items() if k != "rate_limits"}
    _login(backup, "a@x.io")
    text = plain(statusline.render(no_rates, statusline.DARK, backup))
    assert "#1 a@x.io" in text and "next: #2" in text
    assert re.search(r"5h .*  12%", text)  # slot 1's cached figures, not slot 2's
    _login(backup, "z@x.io")  # not a saved account: no slot, and no slot's figures
    text = plain(statusline.render(no_rates, statusline.DARK, backup))
    assert "b@x.io" not in text and "5h" not in text and "next: #1" in text


def test_stale_cached_bars_are_dimmed(backup):
    no_rates = {k: v for k, v in SAMPLE.items() if k != "rate_limits"}
    assert "\033[2;" not in statusline.render(no_rates, statusline.DARK, backup)  # fetched just now
    path = backup / "cache" / "usage.json"
    table = json.loads(path.read_text())
    table["accounts"]["2"]["fetchedAt"] = NOW - 3600
    path.write_text(json.dumps(table))
    assert "\033[2;" in statusline.render(no_rates, statusline.DARK, backup)
    assert "\033[2;" not in statusline.render(SAMPLE, statusline.DARK, backup)  # live figures never are
    # A fresh status-line reading laid over the old fetch is as old as the reading.
    table["accounts"]["2"]["live"] = {"at": NOW - 10, "five_hour": {"pct": 45.0, "resets_at": "2030-01-01T00:00:00+00:00"}}
    path.write_text(json.dumps(table))
    lines = statusline.render(no_rates, statusline.DARK, backup).splitlines()
    assert "45%" in plain(lines[-3]) and "\033[2;" not in lines[-3]  # 5h: the reading
    assert "60%" in plain(lines[-2]) and "\033[2;" in lines[-2]  # 7d: still the old fetch


def test_weekly_pace_marker(backup):
    ahead = {**SAMPLE, "rate_limits": {
        "five_hour": {"used_percentage": 90, "resets_at": NOW + 600},  # 5h never gets a marker
        "seven_day": {"used_percentage": 60, "resets_at": NOW + 5 * 86400},  # 2 days in: ~29% expected
    }}
    lines = plain(statusline.render(ahead, statusline.DARK, backup)).splitlines()
    assert any(re.match(r"7d .*60% \(ahead\)", line) for line in lines)
    assert not any(line.startswith("5h") and "(ahead)" in line for line in lines)
    # 95% with a day left is under the 15-point threshold.
    assert "(ahead)" not in plain(statusline.render(SAMPLE, statusline.DARK, backup))


def test_narrow_terminal_drops_effort_then_duration_then_next(backup, monkeypatch):
    def lines(cols):
        monkeypatch.setenv("COLUMNS", str(cols))
        return plain(statusline.render(SAMPLE, statusline.DARK, backup)).splitlines()

    assert "1h23m" in lines(200)[0] and "high" in lines(200)[0]
    assert "1h23m" in lines(50)[0] and "high" not in lines(50)[0]
    assert "1h23m" not in lines(40)[0] and "Opus" in lines(40)[0]
    assert "next:" in lines(40)[1] and "next:" not in lines(26)[1] and "#2 b@x.io" in lines(26)[1]
    for line in lines(50)[:2]:
        assert statusline._width(line) <= 46


def test_width_counts_emoji_as_two_columns():
    assert statusline._width("✍️ 4%") == 5
    assert statusline._width("⏱ 1m") == 5
    assert statusline._width("\033[38;2;1;2;3m━━\033[0m") == 2
    assert statusline._width("cafe\u0301") == 4  # a decomposed é: the accent adds no column


def test_no_ccswap_state_still_renders(tmp_path):
    text = plain(statusline.render({"model": {"display_name": "Opus"}}, statusline.DARK, tmp_path))
    assert text.startswith("Opus") and "#" not in text


@pytest.mark.parametrize("stdin", ["", "   ", "not json", "[1, 2]", '{"model": 5}'])
def test_garbage_stdin_exits_zero(stdin, capsys, monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    assert statusline.main() == 0
    assert plain(capsys.readouterr().out) == "Claude"


def test_render_error_falls_back_to_model_name(capsys, monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO('{"model": {"display_name": "Opus"}}'))
    with patch.object(statusline, "render", side_effect=RuntimeError):
        assert statusline.main() == 0
    assert capsys.readouterr().out == "Opus"


def test_never_touches_network_or_keychain(backup, capsys, monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(SAMPLE)))
    boom = AssertionError("statusline must be local-only")
    with (
        patch("urllib.request.urlopen", side_effect=boom),
        patch("ccswap.oauth.request_usage_data", side_effect=boom),
        patch("socket.socket.connect", side_effect=boom),
        patch("ccswap.paths.get_backup_root", return_value=backup),
    ):
        assert statusline.main() == 0
    assert "Opus" in plain(capsys.readouterr().out)


def test_clock_has_no_posix_only_strftime_flags():
    import inspect

    assert "%-" not in inspect.getsource(statusline._clock)
    t = time.mktime((2030, 1, 5, 0, 7, 0, 0, 0, -1))
    assert statusline._clock(t, True) == "jan 5, 12:07am"
    assert statusline._clock(t + 13 * 3600, False) == "1:07pm"


def test_spend_prefers_stdin_spend_limit(backup):
    data = {**SAMPLE, "rate_limits": {**SAMPLE["rate_limits"], "spend_limit": {
        "used_percentage": 50, "resets_at": NOW + 86400, "used_usd": 7.5, "limit_usd": 15,
    }}}
    assert "$7.50/$15.00" in plain(statusline.render(data, statusline.DARK, backup))


def test_bad_spend_numbers_only_touch_that_line(backup):
    row = json.loads((backup / "cache" / "usage.json").read_text())
    row["accounts"]["2"]["lastGood"]["spend"] = {"used": "x", "limit": None, "pct": 1}
    (backup / "cache" / "usage.json").write_text(json.dumps(row))
    text = plain(statusline.render(SAMPLE, statusline.DARK, backup))
    assert "$" not in text and "7d" in text

    row["accounts"]["2"]["lastGood"]["spend"] = {"used": 1, "limit": 2, "pct": "x"}
    (backup / "cache" / "usage.json").write_text(json.dumps(row))
    text = plain(statusline.render(SAMPLE, statusline.DARK, backup))
    assert "xtra" not in text and "7d" in text


def test_spend_without_amounts_shows_percentage():
    from ccswap.statusline import DARK, _spend_line

    line = _spend_line({"used_percentage": 40, "resets_at": None}, None, DARK)
    assert line is not None and "40%" in line


def test_cached_window_past_its_reset_has_no_figure(backup):
    """The cache fallback reads a stale figure: a window whose reset has passed
    prints ``?`` and its reset time, not the percentage of the window that ended."""
    path = backup / "cache" / "usage.json"
    store = json.loads(path.read_text())
    store["accounts"]["2"]["lastGood"]["five_hour"] = {"pct": 77.0, "resets_at": "2020-01-01T00:00:00+00:00"}
    path.write_text(json.dumps(store))
    data = {k: v for k, v in SAMPLE.items() if k != "rate_limits"}
    text = plain(statusline.render(data, statusline.DARK, backup))
    assert "77%" not in text
    assert re.search(r"5h \? reset ", text) and re.search(r"7d .*  60%", text)
    # Claude Code's own live numbers are taken as given.
    assert "24%" in plain(statusline.render(SAMPLE, statusline.DARK, backup))


# -- ingest: status-line readings into the usage cache (upstream #575) --------

from ccswap.usage_store import UsageStore  # noqa: E402

IDENT = {"1": ("a@x.io", "o"), "2": ("b@x.io", "o")}


def _login(backup, email):
    cfg = backup / "claude"
    cfg.mkdir(exist_ok=True)
    (cfg / ".claude.json").write_text(json.dumps(
        {"oauthAccount": {"emailAddress": email, "organizationUuid": "o"}}
    ))


# The fixture's fetched resets, so a reading matches the slot it claims.
FIVE_RESET, SEVEN_RESET = 1893456000, 1893542400  # 2030-01-01, 2030-01-02 UTC


def _snap(five, seven=95, session="s1", five_reset=FIVE_RESET):
    return {**SAMPLE, "session_id": session, "rate_limits": {
        "five_hour": {"used_percentage": five, "resets_at": five_reset},
        "seven_day": {"used_percentage": seven, "resets_at": SEVEN_RESET},
    }}


def _set_row(backup, num, **windows):
    path = backup / "cache" / "usage.json"
    table = json.loads(path.read_text())
    for key, reset in windows.items():
        table["accounts"][num]["lastGood"][key]["resets_at"] = reset
    path.write_text(json.dumps(table))


def _five(backup, num):
    return UsageStore(backup / "cache").entries(IDENT)[num].last_good["five_hour"]["pct"]


def test_ingest_credits_a_new_reply_to_the_sessions_login(backup):
    _login(backup, "b@x.io")
    assert not statusline.ingest(_snap(50), backup)  # first render: baseline only
    assert _five(backup, "2") == 40
    assert statusline.ingest(_snap(55), backup)
    assert _five(backup, "2") == 55.0
    row = json.loads((backup / "cache" / "usage.json").read_text())["accounts"]["2"]
    assert "seven_day" not in row["live"]  # unchanged 7d is no news
    assert row["lastGood"]["five_hour"]["pct"] == 40  # the fetch itself is untouched
    assert not statusline.ingest(_snap(55), backup)  # same figures: no write


def test_ingest_skips_a_render_across_a_switch(backup):
    _login(backup, "b@x.io")
    statusline.ingest(_snap(50), backup)
    _login(backup, "a@x.io")  # switched between the reply and this render
    assert not statusline.ingest(_snap(91), backup)
    assert _five(backup, "1") == 12 and _five(backup, "2") == 40
    assert not statusline.ingest(_snap(91), backup)  # stale figures stay uncredited
    assert statusline.ingest(_snap(3), backup)  # the first reply as a@x.io
    assert _five(backup, "1") == 3.0


def test_ingest_follows_a_run_profile_login_not_the_active_slot(backup):
    _login(backup, "a@x.io")  # this session's config dir is slot 1's, #2 is active
    statusline.ingest(_snap(20), backup)
    assert statusline.ingest(_snap(21), backup)
    assert _five(backup, "1") == 21.0 and _five(backup, "2") == 40


def test_ingest_ignores_an_unsaved_login(backup):
    _login(backup, "stranger@x.io")
    statusline.ingest(_snap(20), backup)
    assert not statusline.ingest(_snap(21), backup)


def test_a_later_fetch_wins_over_a_status_line_reading(backup):
    _login(backup, "b@x.io")
    statusline.ingest(_snap(50), backup)
    statusline.ingest(_snap(55), backup)
    path = backup / "cache" / "usage.json"
    table = json.loads(path.read_text())
    table["accounts"]["2"]["fetchedAt"] = table["accounts"]["2"]["live"]["at"] + 1
    path.write_text(json.dumps(table))
    assert _five(backup, "2") == 40


def test_main_never_fails_on_ingest(backup):
    with (
        patch("sys.stdin", io.StringIO(json.dumps(_snap(50)))),
        patch("ccswap.paths.get_backup_root", return_value=backup),
        patch.object(statusline, "ingest", side_effect=RuntimeError),
    ):
        assert statusline.main() == 0


def test_ingest_rejects_figures_from_a_token_the_session_still_holds(backup):
    # Config says b@x.io, but the replies still come from a@x.io's cached
    # token: their 7d reset is a@x.io's, not b@x.io's.
    _set_row(backup, "2", seven_day="2030-01-05T00:00:00+00:00")
    _login(backup, "b@x.io")
    statusline.ingest(_snap(50), backup)
    assert not statusline.ingest(_snap(92), backup)
    assert _five(backup, "2") == 40


def test_ingest_needs_one_open_window_to_compare(backup):
    _set_row(backup, "2", five_hour="2020-01-01T00:00:00+00:00",
             seven_day="2020-01-01T00:00:00+00:00")
    _login(backup, "b@x.io")
    statusline.ingest(_snap(50), backup)
    assert not statusline.ingest(_snap(55), backup)


def test_ingest_waits_out_a_fresh_switch(backup):
    seq_path = backup / "sequence.json"
    seq = json.loads(seq_path.read_text())
    seq["lastSwitchAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    seq_path.write_text(json.dumps(seq))
    _login(backup, "b@x.io")
    statusline.ingest(_snap(50), backup)
    assert not statusline.ingest(_snap(55), backup)


def test_a_new_reading_keeps_the_other_live_window(backup):
    _login(backup, "b@x.io")
    statusline.ingest(_snap(50, seven=95), backup)
    assert statusline.ingest(_snap(50, seven=96), backup)
    assert statusline.ingest(_snap(55, seven=96), backup)
    entry = UsageStore(backup / "cache").entries(IDENT)["2"]
    assert entry.last_good["five_hour"]["pct"] == 55.0
    assert entry.last_good["seven_day"]["pct"] == 96.0
    assert entry.fetched_last_good["seven_day"]["pct"] == 60  # what the planner sees


def test_a_reading_that_arrived_before_a_newer_fetch_is_dropped(backup):
    # The collector saves a fetch after the render arrived but before
    # observe() takes the lock: the older figures must not cover it.
    _login(backup, "b@x.io")
    statusline.ingest(_snap(50), backup)
    path = backup / "cache" / "usage.json"
    real_observe = UsageStore.observe

    def fetch_lands_first(self, *args, **kwargs):
        table = json.loads(path.read_text())
        table["accounts"]["2"]["fetchedAt"] = time.time()
        path.write_text(json.dumps(table))
        return real_observe(self, *args, **kwargs)

    with patch.object(UsageStore, "observe", fetch_lands_first):
        assert not statusline.ingest(_snap(55), backup)
    assert "live" not in json.loads(path.read_text())["accounts"]["2"]
    assert _five(backup, "2") == 40


def test_observe_drops_a_reading_older_than_the_live_one(backup):
    store = UsageStore(backup / "cache")
    five = {"five_hour": {"pct": 70.0}}
    assert store.observe("2", IDENT["2"], five, at=NOW + 20)
    assert not store.observe("2", IDENT["2"], {"five_hour": {"pct": 65.0}}, at=NOW + 10)
    assert _five(backup, "2") == 70.0
