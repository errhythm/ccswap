"""Tests for Claude Code stream-json fail-closed quota responses."""

from __future__ import annotations

import io
import json
from unittest.mock import MagicMock, patch

import pytest

from ccswap import cli, session, stream_json
from ccswap.json_output import USAGE_NO_CREDENTIALS, USAGE_RELOGIN_REQUIRED
from ccswap.settings import set_setting
from ccswap.switcher import ClaudeAccountSwitcher


def test_is_claude_stream_json_invocation_requires_both_directions():
    assert stream_json.is_claude_stream_json_invocation(
        ["--output-format", "stream-json", "--input-format", "stream-json", "--verbose"]
    )
    assert stream_json.is_claude_stream_json_invocation(
        ["--output-format=stream-json", "--input-format=stream-json"]
    )
    # One-shot print mode has only --output-format and no control channel on stdin.
    assert not stream_json.is_claude_stream_json_invocation(
        ["-p", "hi", "--output-format", "stream-json"]
    )
    assert not stream_json.is_claude_stream_json_invocation(["--version"])
    assert not stream_json.is_claude_stream_json_invocation([])


def test_resumed_session_id_parses_long_and_short_forms():
    assert stream_json.resumed_session_id(["--resume", "sess-123"]) == "sess-123"
    assert stream_json.resumed_session_id(["--resume=sess-456"]) == "sess-456"
    assert stream_json.resumed_session_id(["-r", "sess-789"]) == "sess-789"
    assert stream_json.resumed_session_id(["--output-format", "stream-json"]) is None


def test_fail_closed_quota_summary_picks_earliest_reset_and_mentions_relogin(
    monkeypatch, tmp_path
):
    backup = tmp_path / "backup"
    backup.mkdir()
    set_setting(backup, "guard.blockThreshold", "95")

    seq = {
        "sequence": [1, 2, 3],
        "accounts": {
            "1": {"email": "later@example.com"},
            "2": {"email": "sooner@example.com"},
            "3": {"email": "dead@example.com"},
        },
    }
    later = {"seven_day": {"pct": 96.0, "resets_at": "2026-12-29T01:00:00Z"}}
    sooner = {"five_hour": {"pct": 99.0, "resets_at": "2026-12-27T18:00:00Z"}}
    sw = MagicMock()
    sw.backup_dir = backup
    sw._get_sequence_data_migrated.return_value = seq
    sw._disabled_from_data.side_effect = ClaudeAccountSwitcher._disabled_from_data
    sw._find_account_slot.return_value = "1"
    sw.account_kind_for.return_value = "oauth"
    sw.usage_entries_by_account.return_value = {
        "1": MagicMock(sentinel=None, decision_value=lambda: later, last_good=later),
        "2": MagicMock(sentinel=None, decision_value=lambda: sooner, last_good=sooner),
        "3": MagicMock(
            sentinel=USAGE_RELOGIN_REQUIRED,
            decision_value=lambda: USAGE_RELOGIN_REQUIRED,
            last_good=None,
        ),
    }
    monkeypatch.setattr(
        session.SessionManager,
        "_default_login_identity",
        staticmethod(lambda: ("later@example.com", "")),
    )

    summary = stream_json.fail_closed_quota_summary(sw)
    assert summary is not None
    assert summary.rate_limit_type == "five_hour"
    assert summary.resets_at_iso == "2026-12-27T18:00:00Z"
    assert summary.resets_at_epoch == 1798394400
    assert "sooner@example.com" in summary.message
    assert "ccswap relogin 3" in summary.message


def test_fail_closed_quota_summary_returns_none_for_pure_auth_outage(
    monkeypatch, tmp_path
):
    backup = tmp_path / "backup"
    backup.mkdir()

    seq = {
        "sequence": [1, 2],
        "accounts": {
            "1": {"email": "a@example.com"},
            "2": {"email": "b@example.com"},
        },
    }
    sw = MagicMock()
    sw.backup_dir = backup
    sw._get_sequence_data_migrated.return_value = seq
    sw._disabled_from_data.side_effect = ClaudeAccountSwitcher._disabled_from_data
    sw._find_account_slot.return_value = "1"
    sw.account_kind_for.return_value = "oauth"
    sw.usage_entries_by_account.return_value = {
        "1": MagicMock(
            sentinel=USAGE_NO_CREDENTIALS,
            decision_value=lambda: USAGE_NO_CREDENTIALS,
            last_good=None,
        ),
        "2": MagicMock(
            sentinel=USAGE_RELOGIN_REQUIRED,
            decision_value=lambda: USAGE_RELOGIN_REQUIRED,
            last_good=None,
        ),
    }
    monkeypatch.setattr(
        session.SessionManager,
        "_default_login_identity",
        staticmethod(lambda: ("a@example.com", "")),
    )

    assert stream_json.fail_closed_quota_summary(sw) is None


def _switcher_with_usage(monkeypatch, tmp_path, *usage):
    """A switcher whose accounts 1..n have the given cached usage windows."""
    backup = tmp_path / "backup"
    backup.mkdir()
    sw = MagicMock()
    sw.backup_dir = backup
    sw._get_sequence_data_migrated.return_value = {
        "sequence": list(range(1, len(usage) + 1)),
        "accounts": {str(n): {"email": f"{n}@example.com"} for n in range(1, len(usage) + 1)},
    }
    sw._disabled_from_data.side_effect = ClaudeAccountSwitcher._disabled_from_data
    sw._find_account_slot.return_value = "1"
    sw.account_kind_for.return_value = "oauth"
    sw.usage_entries_by_account.return_value = {
        str(n): MagicMock(sentinel=None, decision_value=lambda u=u: u, last_good=u)
        for n, u in enumerate(usage, 1)
    }
    monkeypatch.setattr(
        session.SessionManager,
        "_default_login_identity",
        staticmethod(lambda: ("1@example.com", "")),
    )
    return sw


BOTH_OVER = {
    "five_hour": {"pct": 100.0, "resets_at": "2026-12-28T12:00:00Z"},
    "seven_day": {"pct": 99.0, "resets_at": "2026-12-31T00:00:00Z"},
}


def test_fail_closed_quota_summary_waits_for_every_window_over_its_gate(monkeypatch, tmp_path):
    """The 5-hour window is further over, but the weekly one still blocks after it resets."""
    summary = stream_json.fail_closed_quota_summary(
        _switcher_with_usage(monkeypatch, tmp_path, BOTH_OVER)
    )
    assert summary is not None
    assert summary.rate_limit_type == "seven_day"
    assert summary.resets_at_iso == "2026-12-31T00:00:00Z"
    assert summary.resets_at_epoch == 1798675200
    assert "7d 99%, resets 2026-12-31T00:00:00Z" in summary.message


def test_fail_closed_quota_summary_reports_the_account_that_frees_up_first(monkeypatch, tmp_path):
    """Account 1 has the earliest single reset; account 2 is usable first."""
    weekly = {
        "five_hour": {"pct": 10.0, "resets_at": "2026-12-28T11:00:00Z"},
        "seven_day": {"pct": 98.0, "resets_at": "2026-12-29T00:00:00Z"},
    }
    summary = stream_json.fail_closed_quota_summary(
        _switcher_with_usage(monkeypatch, tmp_path, BOTH_OVER, weekly)
    )
    assert summary is not None
    assert summary.rate_limit_type == "seven_day"
    assert summary.resets_at_iso == "2026-12-29T00:00:00Z"


def test_fail_closed_quota_summary_reset_is_unknown_when_a_blocking_window_has_none(
    monkeypatch, tmp_path
):
    unknown = {
        "five_hour": {"pct": 100.0, "resets_at": "2026-12-28T12:00:00Z"},
        "seven_day": {"pct": 99.0, "resets_at": None},
    }
    summary = stream_json.fail_closed_quota_summary(
        _switcher_with_usage(monkeypatch, tmp_path, unknown)
    )
    assert summary is not None
    assert summary.rate_limit_type == "seven_day"
    assert summary.resets_at_iso is None
    assert summary.resets_at_epoch is None


def test_fail_closed_quota_summary_returns_none_when_no_account_is_over_its_gate(
    monkeypatch, tmp_path
):
    roomy = {"five_hour": {"pct": 20.0, "resets_at": "2026-12-28T12:00:00Z"}}
    sw = _switcher_with_usage(monkeypatch, tmp_path, roomy)
    assert stream_json.fail_closed_quota_summary(sw) is None


def test_serve_fail_closed_stream_json_answers_probe_and_user_turn():
    summary = stream_json.FailClosedQuotaSummary(
        rate_limit_type="seven_day",
        resets_at_iso="2026-12-29T01:00:00Z",
        resets_at_epoch=1798506000,
        message="Claude usage limit reached (ccswap fail-closed).",
    )
    stdin = io.StringIO(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "control_request",
                        "request_id": "req-init",
                        "request": {"subtype": "initialize"},
                    }
                ),
                json.dumps(
                    {
                        "type": "control_request",
                        "request_id": "req-usage",
                        "request": {"subtype": "get_usage"},
                    }
                ),
                json.dumps(
                    {
                        "type": "control_request",
                        "request_id": "req-settings",
                        "request": {"subtype": "get_settings"},
                    }
                ),
                json.dumps(
                    {
                        "type": "user",
                        "session_id": "sess-existing",
                        "message": {"role": "user", "content": "hello"},
                    }
                ),
            ]
        )
        + "\n"
    )
    stdout = io.StringIO()

    rc = stream_json.serve_fail_closed_stream_json(
        summary, session_id="sess-resumed", stdin=stdin, stdout=stdout
    )
    assert rc == 0
    frames = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert [f["type"] for f in frames] == [
        "control_response",
        "control_response",
        "control_response",
        "system",
        "rate_limit_event",
        "result",
    ]
    assert frames[0]["response"]["request_id"] == "req-init"
    assert frames[0]["response"]["subtype"] == "success"
    assert frames[0]["response"]["response"]["account"]["tokenSource"] == "oauth"

    usage_resp = frames[1]["response"]["response"]
    assert usage_resp["rate_limits_available"] is True
    assert usage_resp["rate_limits"]["seven_day"] == {
        "utilization": 100,
        "resets_at": "2026-12-29T01:00:00Z",
    }

    assert frames[2]["response"]["subtype"] == "error"

    assert frames[3]["subtype"] == "init"
    assert frames[3]["session_id"] == "sess-resumed"

    assert frames[4]["rate_limit_info"] == {
        "status": "rejected",
        "rateLimitType": "seven_day",
        "utilization": 1.0,
        "resetsAt": 1798506000,
    }
    assert frames[4]["session_id"] == "sess-resumed"

    assert frames[5]["subtype"] == "success"
    assert frames[5]["is_error"] is True
    assert frames[5]["api_error_status"] == 429
    assert frames[5]["num_turns"] == 0
    assert frames[5]["session_id"] == "sess-resumed"
    assert frames[5]["result"] == summary.message


def test_run_command_fail_closed_writes_stream_json_to_real_stdout(
    tmp_path, monkeypatch, capsys
):
    backup = tmp_path / "backup"
    backup.mkdir()
    summary = stream_json.FailClosedQuotaSummary(
        rate_limit_type="seven_day",
        resets_at_iso="2026-12-29T01:00:00Z",
        resets_at_epoch=1798506000,
        message="Claude usage limit reached (ccswap fail-closed).",
    )
    fake_stdin = io.StringIO(
        json.dumps(
            {
                "type": "control_request",
                "request_id": "req-1",
                "request": {"subtype": "get_usage"},
            }
        )
        + "\n"
    )
    monkeypatch.setattr("sys.stdin", fake_stdin)

    sw = MagicMock()
    sw.backup_dir = backup
    sw.account_for_directory.return_value = (None, None, "")
    sw._is_running_in_container.return_value = False

    with (
        patch("ccswap.cli.ClaudeAccountSwitcher", return_value=sw),
        patch("ccswap.session.auto_pick_slot", return_value=None),
        patch("ccswap.stream_json.fail_closed_quota_summary", return_value=summary),
    ):
        with pytest.raises(SystemExit) as exc:
            cli._run_command(
                [
                    "--auto-pick",
                    "--fail-closed",
                    "--quiet",
                    "--",
                    "--output-format",
                    "stream-json",
                    "--input-format",
                    "stream-json",
                ]
            )
    assert exc.value.code == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    frame = json.loads(captured.out.strip())
    assert frame["type"] == "control_response"
    assert frame["response"]["response"]["rate_limits"]["seven_day"]["utilization"] == 100


def test_run_command_fail_closed_exits_3_when_stream_json_has_no_quota_block(
    tmp_path, capsys
):
    backup = tmp_path / "backup"
    backup.mkdir()
    sw = MagicMock()
    sw.backup_dir = backup
    sw.account_for_directory.return_value = (None, None, "")
    sw._is_running_in_container.return_value = False

    with (
        patch("ccswap.cli.ClaudeAccountSwitcher", return_value=sw),
        patch("ccswap.session.auto_pick_slot", return_value=None),
        patch("ccswap.stream_json.fail_closed_quota_summary", return_value=None),
    ):
        with pytest.raises(SystemExit) as exc:
            cli._run_command(
                [
                    "--auto-pick",
                    "--fail-closed",
                    "--quiet",
                    "--",
                    "--output-format",
                    "stream-json",
                    "--input-format",
                    "stream-json",
                ]
            )
    assert exc.value.code == 3
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "--fail-closed" in captured.err
