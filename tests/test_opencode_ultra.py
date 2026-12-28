"""Tests for the isolated OpenCode Google AI Ultra provider."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import subprocess
import sys
import textwrap
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

try:
    import fcntl
    import pwd
except ImportError:  # Windows
    pytest.skip("OpenCode Ultra is POSIX-only", allow_module_level=True)

from ccswap.exceptions import ClaudeSwitchError
from ccswap import cli, providers
from ccswap.appearance import cli_should_probe
from ccswap.notify import EventNotifier
from ccswap.opencode_ultra import (
    MODEL_RATES_PER_1M,
    OpenCodeUltraAccountSwitcher,
    OpenCodeUltraError,
    compute_dpop_thumbprint,
    parse_reset_countdown_seconds,
)
from ccswap.settings import NOTIFY_DEFAULT_EVENTS, NotifySettings


def _sample_dpop_key(suffix: str = "1") -> dict:
    return {
        "kty": "EC",
        "crv": "P-256",
        "x": f"pub-x-{suffix}",
        "y": f"pub-y-{suffix}",
        "d": f"SECRET-DPOP-SCALAR-{suffix}",
    }


def _sample_cred_value(
    email: str = "user1@gmail.com",
    sub: str = "sub-1001",
    *,
    access: str = "ya29.access-1",
    refresh: str = "1//refresh-1",
    expires: int = 1_800_000_000_000,
    dpop_key: dict | None = None,
    dpop_nonce: str = "nonce-1",
    method_id: str = "google",
    cred_type: str = "oauth",
) -> dict:
    metadata: dict = {"email": email, "sub": sub, "dpopNonce": dpop_nonce}
    if dpop_key is not None:
        metadata["dpopKey"] = dpop_key
    return {
        "type": cred_type,
        "methodID": method_id,
        "access": access,
        "refresh": refresh,
        "expires": expires,
        "metadata": metadata,
    }


def _init_opencode_db(db_path: Path, *, cred_value: dict | None = None) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            PRAGMA journal_mode = WAL;
            CREATE TABLE IF NOT EXISTS credential (
                id TEXT PRIMARY KEY,
                integration_id TEXT NOT NULL,
                label TEXT,
                active INTEGER DEFAULT 1,
                value TEXT NOT NULL,
                time_created INTEGER,
                time_updated INTEGER
            );
            CREATE TABLE IF NOT EXISTS session_v2 (
                id TEXT PRIMARY KEY,
                fork_session_id TEXT,
                fork_boundary TEXT,
                time_created INTEGER
            );
            CREATE TABLE IF NOT EXISTS session_message (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                seq INTEGER NOT NULL,
                type TEXT NOT NULL,
                time_created INTEGER NOT NULL,
                time_updated INTEGER,
                data TEXT NOT NULL
            );
            """
        )
        if cred_value is not None:
            now_ms = int(time.time() * 1000)
            conn.execute(
                """
                INSERT INTO credential (id, integration_id, label, active, value, time_created, time_updated)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "cred-1",
                    "google-ai-plan",
                    cred_value.get("metadata", {}).get("email", ""),
                    1,
                    json.dumps(cred_value),
                    now_ms,
                    now_ms,
                ),
            )
        conn.commit()
    finally:
        conn.close()


def _insert_message(
    db_path: Path,
    *,
    msg_id: str,
    session_id: str = "sess-1",
    seq: int = 1,
    msg_type: str = "assistant",
    created_ms: int,
    data: dict,
) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            INSERT INTO session_message (id, session_id, seq, type, time_created, time_updated, data)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (msg_id, session_id, seq, msg_type, created_ms, created_ms, json.dumps(data)),
        )
        conn.commit()
    finally:
        conn.close()


def _write_fake_opencode(bin_path: Path, script_body: str) -> Path:
    bin_path.parent.mkdir(parents=True, exist_ok=True)
    bin_path.write_text(f"#!{sys.executable}\n{textwrap.dedent(script_body)}", encoding="utf-8")
    bin_path.chmod(0o755)
    return bin_path


def _make_fake_login_opencode(
    tmp_path: Path,
    *,
    cred_value: dict,
    canary_mode: str = "ok",
    login_exit: int = 0,
    env_dump_path: Path | None = None,
) -> Path:
    cfg = {
        "cred_value": cred_value,
        "canary_mode": canary_mode,
        "login_exit": login_exit,
        "env_dump_path": str(env_dump_path) if env_dump_path else None,
    }
    cfg_path = tmp_path / f"fake-opencode-{time.time_ns()}.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    script = f"""
    import json, os, sqlite3, sys, time
    from pathlib import Path

    cfg = json.loads(Path({str(cfg_path)!r}).read_text(encoding="utf-8"))
    args = sys.argv[1:]
    if cfg["env_dump_path"]:
        Path(cfg["env_dump_path"]).write_text(json.dumps({{
            "argv": args,
            "XDG_DATA_HOME": os.environ.get("XDG_DATA_HOME"),
            "XDG_CONFIG_HOME": os.environ.get("XDG_CONFIG_HOME"),
            "XDG_CACHE_HOME": os.environ.get("XDG_CACHE_HOME"),
            "XDG_STATE_HOME": os.environ.get("XDG_STATE_HOME"),
            "OPENCODE_CONFIG_DIR": os.environ.get("OPENCODE_CONFIG_DIR"),
            "OPENCODE_DISABLE_AUTOUPDATE": os.environ.get("OPENCODE_DISABLE_AUTOUPDATE"),
            "OPENCODE_DISABLE_CLAUDE_CODE": os.environ.get("OPENCODE_DISABLE_CLAUDE_CODE"),
            "OPENCODE_DISABLE_CLAUDE_CODE_SKILLS": os.environ.get("OPENCODE_DISABLE_CLAUDE_CODE_SKILLS"),
            "OPENCODE_DISABLE_CLAUDE_CODE_PROMPT": os.environ.get("OPENCODE_DISABLE_CLAUDE_CODE_PROMPT"),
            "OPENCODE_DISABLE_PROJECT_CONFIG": os.environ.get("OPENCODE_DISABLE_PROJECT_CONFIG"),
            "OPENCODE_CONFIG": os.environ.get("OPENCODE_CONFIG"),
            "OPENCODE_CONFIG_CONTENT": os.environ.get("OPENCODE_CONFIG_CONTENT"),
        }}), encoding="utf-8")

    db_path = Path(os.environ["XDG_DATA_HOME"]) / "opencode" / "opencode.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.executescript('''
        PRAGMA journal_mode = WAL;
        CREATE TABLE IF NOT EXISTS credential (
            id TEXT PRIMARY KEY,
            integration_id TEXT NOT NULL,
            label TEXT,
            active INTEGER DEFAULT 1,
            value TEXT NOT NULL,
            time_created INTEGER,
            time_updated INTEGER
        );
        CREATE TABLE IF NOT EXISTS session_v2 (
            id TEXT PRIMARY KEY,
            fork_session_id TEXT,
            fork_boundary TEXT,
            time_created INTEGER
        );
        CREATE TABLE IF NOT EXISTS session_message (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            seq INTEGER NOT NULL,
            type TEXT NOT NULL,
            time_created INTEGER NOT NULL,
            time_updated INTEGER,
            data TEXT NOT NULL
        );
    ''')
    now_ms = int(time.time() * 1000)

    if "auth" in args and "login" in args:
        if cfg["login_exit"] != 0:
            conn.close()
            sys.exit(cfg["login_exit"])
        conn.execute(
            "INSERT OR REPLACE INTO credential (id, integration_id, label, active, value, time_created, time_updated) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("cred-1", "google-ai-plan", cfg["cred_value"].get("metadata", {{}}).get("email", ""), 1, json.dumps(cfg["cred_value"]), now_ms, now_ms),
        )
        conn.commit()
        conn.close()
        sys.exit(0)

    if args[:1] == ["run"]:
        mode = cfg["canary_mode"]
        if mode == "ok":
            data = {{
                "role": "assistant",
                "model": {{"providerID": "google-ai-plan", "modelID": "gemini-3.5-flash-lite"}},
                "tokens": {{"input": 12, "output": 2, "reasoning": 0, "cache": {{"read": 0, "write": 0}}}},
                "time": {{"created": now_ms, "completed": now_ms}},
                "finish": "stop",
            }}
            conn.execute(
                "INSERT INTO session_message (id, session_id, seq, type, time_created, time_updated, data) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("msg-canary", "sess-canary", 1, "assistant", now_ms, now_ms, json.dumps(data)),
            )
            conn.commit()
            conn.close()
            print(json.dumps({{"type": "text", "text": "OK"}}))
            sys.exit(0)
        if mode == "402":
            msg = "You've reached your monthly Google AI Ultra allowance in third-party apps. It resets in 4d 3h."
            data = {{
                "role": "assistant",
                "model": {{"providerID": "google-ai-plan", "modelID": "gemini-3.5-flash-lite"}},
                "tokens": {{"input": 0, "output": 0, "reasoning": 0, "cache": {{"read": 0, "write": 0}}}},
                "time": {{"created": now_ms, "completed": now_ms}},
                "finish": "error",
                "error": {{"type": "api_error", "message": msg}},
            }}
            conn.execute(
                "INSERT INTO session_message (id, session_id, seq, type, time_created, time_updated, data) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("msg-canary-402", "sess-canary", 1, "assistant", now_ms, now_ms, json.dumps(data)),
            )
            conn.commit()
            conn.close()
            print(msg, file=sys.stderr)
            sys.exit(1)
        if mode == "ineligible":
            msg = "Your Google account doesn't have an eligible Google AI Ultra plan."
            data = {{
                "role": "assistant",
                "model": {{"providerID": "google-ai-plan", "modelID": "gemini-3.5-flash-lite"}},
                "tokens": {{"input": 0, "output": 0, "reasoning": 0, "cache": {{"read": 0, "write": 0}}}},
                "time": {{"created": now_ms, "completed": now_ms}},
                "finish": "error",
                "error": {{"type": "api_error", "message": msg}},
            }}
            conn.execute(
                "INSERT INTO session_message (id, session_id, seq, type, time_created, time_updated, data) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("msg-canary-ineligible", "sess-canary", 1, "assistant", now_ms, now_ms, json.dumps(data)),
            )
            conn.commit()
            conn.close()
            print(msg, file=sys.stderr)
            sys.exit(1)
    conn.close()
    sys.exit(0)
    """
    return _write_fake_opencode(tmp_path / f"bin-{time.time_ns()}" / "opencode", script)


# ---------------------------------------------------------------------------
# Custody, enrollment, and re-authentication
# ---------------------------------------------------------------------------


def test_login_enrolls_personal_gmail_with_isolated_xdg_and_clean_config(temp_home, tmp_path, monkeypatch):
    env_dump = tmp_path / "env-dump.json"
    cred = _sample_cred_value("user1@gmail.com", "sub-user1", dpop_key=_sample_dpop_key("user1"))
    fake_bin = _make_fake_login_opencode(tmp_path, cred_value=cred, canary_mode="ok", env_dump_path=env_dump)
    monkeypatch.setenv("OPENCODE_BIN", str(fake_bin))
    monkeypatch.setenv("OPENCODE_CONFIG", "/should/be/stripped.json")
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", '{"plugin": ["example-router-plugin"]}')

    # Pre-create a decoy default ~/.local/share/opencode to prove login never touches it.
    default_opencode = temp_home / ".local" / "share" / "opencode"
    default_opencode.mkdir(parents=True)
    sentinel_file = default_opencode / "sentinel.txt"
    sentinel_file.write_text("track-1", encoding="utf-8")

    switcher = OpenCodeUltraAccountSwitcher()
    result = switcher.login()

    assert result["number"] == 1
    assert result["email"] == "user1@gmail.com"
    assert result["exhausted"] is False

    # Verify isolated environment flags passed to opencode.
    dumped = json.loads(env_dump.read_text(encoding="utf-8"))
    assert dumped["OPENCODE_DISABLE_AUTOUPDATE"] == "1"
    assert dumped["OPENCODE_DISABLE_CLAUDE_CODE"] == "1"
    assert dumped["OPENCODE_DISABLE_CLAUDE_CODE_SKILLS"] == "1"
    assert dumped["OPENCODE_DISABLE_CLAUDE_CODE_PROMPT"] == "1"
    assert dumped["OPENCODE_DISABLE_PROJECT_CONFIG"] == "1"
    assert dumped["OPENCODE_CONFIG"] is None
    assert dumped["OPENCODE_CONFIG_CONTENT"] is None

    # Verify roster permissions and zero secret leakage.
    roster_text = switcher.sequence_file.read_text(encoding="utf-8")
    assert "SECRET-DPOP-SCALAR" not in roster_text
    assert "ya29.access" not in roster_text
    assert "1//refresh" not in roster_text
    roster = json.loads(roster_text)
    assert roster["accounts"]["1"]["active"] is False
    assert roster["accounts"]["1"]["email"] == "user1@gmail.com"
    assert roster["accounts"]["1"]["sub"] == "sub-user1"
    assert stat.S_IMODE(switcher.sequence_file.stat().st_mode) == 0o600

    # Verify promoted XDG directory permissions and clean opencode.json.
    acct_dir = switcher.account_xdg_dir("1")
    assert stat.S_IMODE(acct_dir.stat().st_mode) == 0o700
    for sub_name in ("data", "config", "cache", "state"):
        assert stat.S_IMODE((acct_dir / sub_name).stat().st_mode) == 0o700
    cfg_path = acct_dir / "config" / "opencode" / "opencode.json"
    assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600
    cfg_doc = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert cfg_doc == {
        "$schema": "https://opencode.ai/config.json",
        "model": "google-ai-plan/gemini-4-neon",
    }
    assert '"plugin"' not in cfg_path.read_text(encoding="utf-8")

    # Verify Track 1 default dir untouched and staging dir cleaned up.
    assert list(default_opencode.iterdir()) == [sentinel_file]
    assert sentinel_file.read_text(encoding="utf-8") == "track-1"
    staging_entries = list(switcher.staging_dir.iterdir()) if switcher.staging_dir.exists() else []
    assert staging_entries == []


def test_login_enrolls_already_402_account_and_persists_resets_at(temp_home, tmp_path, monkeypatch):
    cred = _sample_cred_value("user2@gmail.com", "sub-user2", dpop_key=_sample_dpop_key("user2"))
    fake_bin = _make_fake_login_opencode(tmp_path, cred_value=cred, canary_mode="402")
    monkeypatch.setenv("OPENCODE_BIN", str(fake_bin))

    switcher = OpenCodeUltraAccountSwitcher()
    result = switcher.login()

    assert result["number"] == 1
    assert result["exhausted"] is True
    assert result["resetsAt"] is not None

    usage_state = json.loads((switcher.backup_dir / "usage-1.json").read_text(encoding="utf-8"))
    assert usage_state["exhaustedAt"] is not None
    assert usage_state["resetsAt"] == result["resetsAt"]
    assert "SECRET-DPOP-SCALAR" not in json.dumps(usage_state)


@pytest.mark.parametrize(
    "case,cred_kwargs,canary_mode,match",
    [
        (
            "workspace_domain",
            {"email": "user@workspace.example.com", "sub": "sub-ws", "dpop_key": _sample_dpop_key("ws")},
            "ok",
            "gmail.com",
        ),
        (
            "missing_dpop",
            {"email": "nodpop@gmail.com", "sub": "sub-nd", "dpop_key": None},
            "ok",
            "dpopKey",
        ),
        (
            "missing_refresh",
            {"email": "noref@gmail.com", "sub": "sub-nr", "refresh": "", "dpop_key": _sample_dpop_key("nr")},
            "ok",
            "refresh",
        ),
        (
            "ineligible_plan",
            {"email": "free@gmail.com", "sub": "sub-free", "dpop_key": _sample_dpop_key("free")},
            "ineligible",
            "eligible",
        ),
    ],
)
def test_login_rejects_invalid_or_ineligible_accounts_and_cleans_staging(
    temp_home, tmp_path, monkeypatch, case, cred_kwargs, canary_mode, match
):
    cred = _sample_cred_value(**cred_kwargs)
    fake_bin = _make_fake_login_opencode(tmp_path, cred_value=cred, canary_mode=canary_mode)
    monkeypatch.setenv("OPENCODE_BIN", str(fake_bin))

    switcher = OpenCodeUltraAccountSwitcher()
    with pytest.raises(OpenCodeUltraError, match=match):
        switcher.login()

    assert not switcher.sequence_file.exists() or json.loads(switcher.sequence_file.read_text())["accounts"] == {}
    staging_entries = list(switcher.staging_dir.iterdir()) if switcher.staging_dir.exists() else []
    assert staging_entries == []


def test_login_rejects_duplicate_sub_or_email(temp_home, tmp_path, monkeypatch):
    cred1 = _sample_cred_value("user1@gmail.com", "sub-dup", dpop_key=_sample_dpop_key("1"))
    fake1 = _make_fake_login_opencode(tmp_path, cred_value=cred1, canary_mode="ok")
    monkeypatch.setenv("OPENCODE_BIN", str(fake1))
    switcher = OpenCodeUltraAccountSwitcher()
    switcher.login()

    cred_same_sub = _sample_cred_value("alias@gmail.com", "sub-dup", dpop_key=_sample_dpop_key("2"))
    fake2 = _make_fake_login_opencode(tmp_path, cred_value=cred_same_sub, canary_mode="ok")
    monkeypatch.setenv("OPENCODE_BIN", str(fake2))
    with pytest.raises(OpenCodeUltraError, match="already enrolled"):
        switcher.login()


def test_login_interrupted_or_nonzero_leaves_roster_untouched_and_cleans_staging(temp_home, tmp_path, monkeypatch):
    cred = _sample_cred_value("abort@gmail.com", "sub-abort", dpop_key=_sample_dpop_key("a"))
    fake_bin = _make_fake_login_opencode(tmp_path, cred_value=cred, login_exit=130)
    monkeypatch.setenv("OPENCODE_BIN", str(fake_bin))
    switcher = OpenCodeUltraAccountSwitcher()

    with pytest.raises(OpenCodeUltraError):
        switcher.login()

    assert not switcher.sequence_file.exists()
    staging_entries = list(switcher.staging_dir.iterdir()) if switcher.staging_dir.exists() else []
    assert staging_entries == []


def test_reauth_updates_credential_only_and_preserves_session_history(temp_home, tmp_path, monkeypatch):
    cred1 = _sample_cred_value(
        "user1@gmail.com", "sub-user1", access="old-access", refresh="old-refresh", dpop_key=_sample_dpop_key("old")
    )
    fake1 = _make_fake_login_opencode(tmp_path, cred_value=cred1, canary_mode="ok")
    monkeypatch.setenv("OPENCODE_BIN", str(fake1))
    switcher = OpenCodeUltraAccountSwitcher()
    switcher.login()

    # Add existing client session history to canonical DB.
    db_path = switcher.account_db_path("1")
    now_ms = int(time.time() * 1000)
    _insert_message(
        db_path,
        msg_id="msg-keep-history",
        session_id="sess-client",
        seq=1,
        created_ms=now_ms,
        data={
            "role": "assistant",
            "model": {"providerID": "google-ai-plan", "modelID": "gemini-4-neon"},
            "tokens": {"input": 100, "output": 50, "reasoning": 0, "cache": {"read": 0, "write": 0}},
            "finish": "stop",
        },
    )

    cred2 = _sample_cred_value(
        "user1@gmail.com", "sub-user1", access="new-access", refresh="new-refresh", dpop_key=_sample_dpop_key("new")
    )
    fake2 = _make_fake_login_opencode(tmp_path, cred_value=cred2, canary_mode="ok")
    monkeypatch.setenv("OPENCODE_BIN", str(fake2))

    switcher.login(reauth="1")

    conn = sqlite3.connect(str(db_path))
    try:
        (raw_val,) = conn.execute(
            "SELECT value FROM credential WHERE integration_id = 'google-ai-plan'"
        ).fetchone()
        parsed = json.loads(raw_val)
        assert parsed["access"] == "new-access"
        assert parsed["refresh"] == "new-refresh"
        rows = conn.execute("SELECT id FROM session_message WHERE id = 'msg-keep-history'").fetchall()
        assert rows == [("msg-keep-history",)]
    finally:
        conn.close()


def test_reauth_refuses_when_live_lock_is_held(temp_home, tmp_path, monkeypatch):
    cred1 = _sample_cred_value("user1@gmail.com", "sub-user1", access="orig", refresh="orig-r", dpop_key=_sample_dpop_key("1"))
    fake1 = _make_fake_login_opencode(tmp_path, cred_value=cred1, canary_mode="ok")
    monkeypatch.setenv("OPENCODE_BIN", str(fake1))
    switcher = OpenCodeUltraAccountSwitcher()
    switcher.login()

    lock_path = switcher.live_lock_path("1")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        with pytest.raises(OpenCodeUltraError, match="live session"):
            switcher.login(reauth="1")
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_refuses_writes_to_real_home_under_pytest(monkeypatch):
    real_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    monkeypatch.setattr("ccswap.paths.get_backup_root", lambda: real_home / ".claude-swap-backup")
    switcher = OpenCodeUltraAccountSwitcher()
    with pytest.raises(OpenCodeUltraError, match="real user home"):
        switcher._ensure_private_dir(switcher.backup_dir)


# ---------------------------------------------------------------------------
# Read-only spend/402 scanner, fork dedup, sidecar ledger, clamping, sunset, reconciliation
# ---------------------------------------------------------------------------


def _seed_enrolled_account(
    switcher: OpenCodeUltraAccountSwitcher,
    slot: str,
    email: str,
    sub: str,
    *,
    cred_value: dict | None = None,
    disabled: bool = False,
    standby: bool = False,
) -> Path:
    slug = email.split("@")[0]
    xdg_rel = f"accounts/{slot}-{slug}"
    xdg_dir = switcher.backup_dir / xdg_rel
    for sub_dir in ("data/opencode", "config/opencode", "cache", "state"):
        switcher._ensure_private_dir(xdg_dir / sub_dir)
    cfg = xdg_dir / "config" / "opencode" / "opencode.json"
    cfg.write_text(
        json.dumps({"$schema": "https://opencode.ai/config.json", "model": "google-ai-plan/gemini-4-neon"}),
        encoding="utf-8",
    )
    cfg.chmod(0o600)
    db_path = xdg_dir / "data" / "opencode" / "opencode.db"
    _init_opencode_db(
        db_path,
        cred_value=cred_value or _sample_cred_value(email, sub, dpop_key=_sample_dpop_key(slot)),
    )
    db_path.chmod(0o600)
    roster = switcher._roster() if switcher.sequence_file.exists() else {"version": 1, "accounts": {}}
    roster["accounts"][slot] = {
        "email": email,
        "sub": sub,
        "slug": slug,
        "xdgDir": xdg_rel,
        "added": "2026-12-10T00:00:00Z",
        "active": False,
        "disabled": disabled,
        "standby": standby,
    }
    switcher._write_json(switcher.sequence_file, roster)
    return db_path


def test_spend_scanner_sums_session_db_and_sidecar_jsonl_with_fork_and_id_dedup(temp_home):
    switcher = OpenCodeUltraAccountSwitcher()
    db_path = _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    now = time.time()
    t1_ms = int((now - 3600) * 1000)
    t2_ms = int((now - 1800) * 1000)
    fork_created_ms = int((now - 900) * 1000)
    old_ms = int((now - 35 * 86400) * 1000)

    # Parent session message 1 (gemini-4-neon): 1M input ($3), 1M cache.read ($0.15),
    # 1M cache.write ($3), 0.5M output + 0.5M reasoning = 1M output ($15) => $21.15
    neon_data = {
        "role": "assistant",
        "model": {"providerID": "google-ai-plan", "modelID": "gemini-4-neon"},
        "tokens": {
            "input": 1_000_000,
            "output": 500_000,
            "reasoning": 500_000,
            "cache": {"read": 1_000_000, "write": 1_000_000},
        },
        "cost": 0,
        "time": {"created": t1_ms, "completed": t1_ms + 500},
        "finish": "stop",
    }
    _insert_message(db_path, msg_id="m-parent-1", session_id="s-parent", seq=1, created_ms=t1_ms, data=neon_data)

    # Forked session copies m-parent-1 under a new id with same seq=1 and earlier timestamp.
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "INSERT INTO session_v2 (id, fork_session_id, fork_boundary, time_created) VALUES (?, ?, ?, ?)",
        ("s-fork", "s-parent", json.dumps({"type": "through", "messageID": "m-parent-1"}), fork_created_ms),
    )
    conn.commit()
    conn.close()
    _insert_message(db_path, msg_id="m-fork-copy-1", session_id="s-fork", seq=1, created_ms=t1_ms, data=neon_data)

    # Old message (>30d ago) must be excluded.
    _insert_message(db_path, msg_id="m-old", session_id="s-old", seq=1, created_ms=old_ms, data=neon_data)

    # Non-google-ai-plan provider message must be excluded.
    _insert_message(
        db_path,
        msg_id="m-other-provider",
        session_id="s-other",
        seq=1,
        created_ms=t2_ms,
        data={
            "role": "assistant",
            "model": {"providerID": "other-proxy", "modelID": "glm-5.3"},
            "tokens": {"input": 1_000_000, "output": 1_000_000, "reasoning": 0, "cache": {"read": 0, "write": 0}},
            "finish": "stop",
        },
    )

    # Sidecar rows: one duplicate of m-parent-1 (must not double count) + one new flash-lite row.
    # gemini-3.5-flash-lite: 1M input ($0.10), 1M output ($0.40) => $0.50
    flash_data = {
        "role": "assistant",
        "model": {"providerID": "google-ai-plan", "modelID": "gemini-3.5-flash-lite"},
        "tokens": {"input": 1_000_000, "output": 1_000_000, "reasoning": 0, "cache": {"read": 0, "write": 0}},
        "time": {"created": t2_ms, "completed": t2_ms + 200},
        "finish": "stop",
    }
    res = switcher.record_usage(
        "1",
        [
            {"id": "m-parent-1", "session_id": "s-parent", "type": "assistant", "time_created": t1_ms, "data": neon_data},
            {"id": "m-side-1", "session_id": "s-side", "type": "assistant", "time_created": t2_ms, "data": flash_data},
            {"id": "m-side-1", "session_id": "s-side", "type": "assistant", "time_created": t2_ms, "data": flash_data},
        ],
    )
    assert res["added"] == 2

    payload = switcher.list_payload()
    assert payload["provider"] == "opencode-ultra"
    assert payload["activeAccountNumber"] is None
    acct = payload["accounts"][0]
    assert acct["active"] is False
    assert acct["liveSession"] is False
    assert acct["usageStatus"] == "ok"

    neon_in, neon_cr, neon_cw, neon_out = MODEL_RATES_PER_1M["gemini-4-neon"]
    fl_in, _, _, fl_out = MODEL_RATES_PER_1M["gemini-3.5-flash-lite"]
    expected_usd = round((neon_in + neon_cr + neon_cw + neon_out) + (fl_in + fl_out), 4)
    assert acct["usage"]["spend"]["used"] == pytest.approx(expected_usd, rel=1e-4)
    assert acct["usage"]["spend"]["currency"] == "USD"
    assert acct["usage"]["scoped"][0]["name"] == "30d Ultra"
    assert acct["usage"]["scoped"][0]["window"] == "30d"
    assert acct["windows"][0]["durationS"] == 30 * 86400


def test_session_db_402_capture_sets_resets_at_learned_cap_and_clamps_after_recovery(temp_home):
    switcher = OpenCodeUltraAccountSwitcher()
    db_path = _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    now = time.time()
    t_spend_ms = int((now - 600) * 1000)
    t_err_ms = int((now - 120) * 1000)

    # Spend $180 on gemini-4-carbon (9M output @ $20/1M = $180).
    _insert_message(
        db_path,
        msg_id="m-spend-1",
        seq=1,
        created_ms=t_spend_ms,
        data={
            "role": "assistant",
            "model": {"providerID": "google-ai-plan", "modelID": "gemini-4-carbon"},
            "tokens": {"input": 0, "output": 9_000_000, "reasoning": 0, "cache": {"read": 0, "write": 0}},
            "time": {"created": t_spend_ms, "completed": t_spend_ms + 1000},
            "finish": "stop",
        },
    )
    # 402 error row with NO HTTP status field, only error.type and error.message.
    _insert_message(
        db_path,
        msg_id="m-err-402",
        seq=2,
        created_ms=t_err_ms,
        data={
            "role": "assistant",
            "model": {"providerID": "google-ai-plan", "modelID": "gemini-4-carbon"},
            "tokens": {"input": 0, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}},
            "time": {"created": t_err_ms, "completed": t_err_ms},
            "finish": "error",
            "error": {
                "type": "api_error",
                "message": "You've reached your monthly Google AI Ultra allowance in third-party apps. It resets in 4d 3h.",
            },
        },
    )

    payload = switcher.list_payload()
    acct = payload["accounts"][0]
    assert acct["usageStatus"] == "ok"
    assert acct["usage"]["spend"]["pct"] == 100.0
    assert acct["usage"]["spend"]["limitReached"] is True
    assert acct["usage"]["spend"]["limit"] == pytest.approx(180.0, abs=0.01)
    assert acct["usage"]["scoped"][0]["pct"] == 100.0

    expected_reset = datetime.fromtimestamp(t_err_ms / 1000.0, tz=timezone.utc) + timedelta(days=4, hours=3)
    expected_reset_iso = expected_reset.isoformat(timespec="seconds").replace("+00:00", "Z")
    assert acct["usage"]["scoped"][0]["resetsAt"] == expected_reset_iso

    # Evidence-based auto-recovery: a newer successful turn ($5 more -> $185 total > $180 cap)
    # clears exhaustion early AND clamps pct to 99.0 with limitReached absent/False.
    t_recover_ms = int((now - 10) * 1000)
    _insert_message(
        db_path,
        msg_id="m-recover",
        seq=3,
        created_ms=t_recover_ms,
        data={
            "role": "assistant",
            "model": {"providerID": "google-ai-plan", "modelID": "gemini-4-carbon"},
            "tokens": {"input": 0, "output": 250_000, "reasoning": 0, "cache": {"read": 0, "write": 0}},
            "time": {"created": t_recover_ms, "completed": t_recover_ms},
            "finish": "stop",
        },
    )

    payload2 = switcher.list_payload()
    acct2 = payload2["accounts"][0]
    assert acct2["usageStatus"] == "ok"
    assert acct2["usage"]["spend"]["used"] == pytest.approx(185.0, abs=0.01)
    assert acct2["usage"]["spend"]["limit"] == pytest.approx(180.0, abs=0.01)
    assert acct2["usage"]["spend"]["pct"] == 99.0
    assert acct2["usage"]["spend"].get("limitReached") is not True
    assert acct2["usage"]["scoped"][0]["pct"] == 99.0
    assert "resetsAt" not in acct2["usage"]["scoped"][0]


def test_pilot_sunset_sets_pilot_expired_and_does_not_auto_recover(temp_home):
    switcher = OpenCodeUltraAccountSwitcher()
    db_path = _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    now_ms = int((time.time() - 60) * 1000)

    _insert_message(
        db_path,
        msg_id="m-ineligible",
        seq=1,
        created_ms=now_ms,
        data={
            "role": "assistant",
            "model": {"providerID": "google-ai-plan", "modelID": "gemini-4-neon"},
            "tokens": {"input": 0, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}},
            "time": {"created": now_ms, "completed": now_ms},
            "finish": "error",
            "error": {
                "type": "api_error",
                "message": "Your Google account doesn't have an eligible Google AI Ultra plan.",
            },
        },
    )

    payload = switcher.list_payload()
    acct = payload["accounts"][0]
    assert acct["usageStatus"] == "pilot_expired"
    assert acct["resetsAt"] is None
    assert acct["usage"] is None

    # Even if a newer message appears, pilot_expired is terminal.
    later_ms = int((time.time() - 5) * 1000)
    _insert_message(
        db_path,
        msg_id="m-later",
        seq=2,
        created_ms=later_ms,
        data={
            "role": "assistant",
            "model": {"providerID": "google-ai-plan", "modelID": "gemini-4-neon"},
            "tokens": {"input": 100, "output": 50, "reasoning": 0, "cache": {"read": 0, "write": 0}},
            "finish": "stop",
        },
    )
    assert switcher.list_payload()["accounts"][0]["usageStatus"] == "pilot_expired"


def test_two_accounts_hitting_402_in_same_hour_emit_two_distinct_notifications(temp_home):
    sent: list[tuple[str, dict, dict]] = []

    def fake_runner(cmd: str, payload: str, env: dict[str, str]) -> int:
        sent.append((cmd, json.loads(payload), env))
        return 0

    notifier = EventNotifier(
        NotifySettings(command="notify-cmd", events=NOTIFY_DEFAULT_EVENTS),
        "opencode-ultra",
        runner=fake_runner,
        background=False,
    )
    switcher = OpenCodeUltraAccountSwitcher(notifier=notifier)
    _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-user1")
    _seed_enrolled_account(switcher, "2", "user2@gmail.com", "sub-user2")

    future = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat(timespec="seconds").replace("+00:00", "Z")
    switcher.record_402("1", resets_at=future, message="monthly allowance reached")
    switcher.record_402("2", resets_at=future, message="monthly allowance reached")
    # Repeat on slot 1 within the same hour must be deduplicated.
    switcher.record_402("1", resets_at=future, message="monthly allowance reached again")

    assert len(sent) == 2
    sub1_hash = hashlib.sha256(b"sub-user1").hexdigest()[:12]
    sub2_hash = hashlib.sha256(b"sub-user2").hexdigest()[:12]
    assert sent[0][1]["dedupKey"] == f"opencode-ultra:1:{sub1_hash}:402"
    assert sent[1][1]["dedupKey"] == f"opencode-ultra:2:{sub2_hash}:402"


def test_export_and_three_way_reconcile_cred(temp_home):
    switcher = OpenCodeUltraAccountSwitcher()
    dpop = _sample_dpop_key("1")
    initial = _sample_cred_value(
        "user1@gmail.com", "sub-1", access="acc-0", refresh="ref-0", expires=1_800_000_000_000, dpop_key=dpop, dpop_nonce="n0"
    )
    db_path = _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1", cred_value=initial)

    exported = switcher.export_cred("1")
    assert exported["integrationID"] == "google-ai-plan"
    assert exported["pre_refresh"] == "ref-0"
    assert exported["pre_expires"] == 1_800_000_000_000
    assert exported["pre_sub"] == "sub-1"
    assert exported["pre_dpop_thumbprint"] == compute_dpop_thumbprint(dpop)

    # Case 1: canonical unchanged, shadow rotated refresh + newer expires -> adopt both.
    shadow_rotated = _sample_cred_value(
        "user1@gmail.com", "sub-1", access="acc-1", refresh="ref-1", expires=1_800_000_010_000, dpop_key=dpop, dpop_nonce="n1"
    )
    res1 = switcher.reconcile_cred("1", {"value": shadow_rotated, "pre_refresh": "ref-0"})
    assert res1["status"] == "updated"
    assert res1["refreshAdopted"] is True
    assert res1["volatileUpdated"] is True
    cur = switcher.export_cred("1")["value"]
    assert cur["refresh"] == "ref-1"
    assert cur["access"] == "acc-1"
    assert cur["expires"] == 1_800_000_010_000
    assert cur["metadata"]["dpopNonce"] == "n1"

    # Case 2: shadow unchanged and older expires -> no-op.
    shadow_older = _sample_cred_value(
        "user1@gmail.com", "sub-1", access="acc-stale", refresh="ref-1", expires=1_800_000_005_000, dpop_key=dpop, dpop_nonce="n-old"
    )
    res2 = switcher.reconcile_cred("1", {"value": shadow_older, "pre_refresh": "ref-1"})
    assert res2["status"] == "unchanged"
    assert switcher.export_cred("1")["value"]["access"] == "acc-1"

    # Case 3: both canonical and shadow diverged from pre_refresh -> record refresh_conflict, do not clobber canonical DB.
    shadow_diverged = _sample_cred_value(
        "user1@gmail.com", "sub-1", access="acc-2", refresh="ref-2", expires=1_800_000_020_000, dpop_key=dpop
    )
    res3 = switcher.reconcile_cred("1", {"value": shadow_diverged, "pre_refresh": "ref-0"})
    assert res3["status"] == "refresh_conflict"
    assert switcher.export_cred("1")["value"]["refresh"] == "ref-1"
    assert switcher.list_payload()["accounts"][0]["usageStatus"] == "refresh_conflict"

    # Case 4: live lock held -> both export_cred and reconcile_cred refuse cleanly.
    lock_path = switcher.live_lock_path("1")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        assert switcher.list_payload()["accounts"][0]["liveSession"] is True
        with pytest.raises(OpenCodeUltraError, match="live session"):
            switcher.export_cred("1")
        with pytest.raises(OpenCodeUltraError, match="live session"):
            switcher.reconcile_cred("1", {"value": shadow_older, "pre_refresh": "ref-1"})
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    assert db_path.exists()


def test_parse_reset_countdown_variants():
    assert parse_reset_countdown_seconds("It resets in 4d 3h.") == 4 * 86400 + 3 * 3600
    assert parse_reset_countdown_seconds("It resets in 2h 15m.") == 2 * 3600 + 15 * 60
    assert parse_reset_countdown_seconds("It resets in 45m.") == 45 * 60
    assert parse_reset_countdown_seconds("no countdown here") is None


# ---------------------------------------------------------------------------
# Fail-closed run wrapper, CLI verbs, registry wiring, and doctor
# ---------------------------------------------------------------------------


def test_run_wrapper_execs_with_env_flags_inherited_lock_and_zero_stdout(temp_home, tmp_path, monkeypatch):
    switcher = OpenCodeUltraAccountSwitcher()
    _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")

    dump_path = tmp_path / "run-child.json"
    lock_path = switcher.live_lock_path("1")
    fake_child = _write_fake_opencode(
        tmp_path / "bin" / "opencode",
        f"""
        import fcntl, json, os, sys
        from pathlib import Path

        # Verify another open of live-1.lock sees LOCK_SH held across os.execv!
        lock_file = Path({str(lock_path)!r})
        fd = os.open(lock_file, os.O_RDWR)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                lock_held = False
                fcntl.flock(fd, fcntl.LOCK_UN)
            except BlockingIOError:
                lock_held = True
        finally:
            os.close(fd)

        Path({str(dump_path)!r}).write_text(json.dumps({{
            "argv": sys.argv[1:],
            "lock_held": lock_held,
            "OPENCODE_PASSWORD": os.environ.get("OPENCODE_PASSWORD"),
            "OPENCODE_SERVER_PASSWORD": os.environ.get("OPENCODE_SERVER_PASSWORD"),
            "OPENCODE_CONFIG_CONTENT": os.environ.get("OPENCODE_CONFIG_CONTENT"),
            "XDG_DATA_HOME": os.environ.get("XDG_DATA_HOME"),
            "XDG_CONFIG_HOME": os.environ.get("XDG_CONFIG_HOME"),
            "XDG_CACHE_HOME": os.environ.get("XDG_CACHE_HOME"),
            "XDG_STATE_HOME": os.environ.get("XDG_STATE_HOME"),
            "OPENCODE_CONFIG_DIR": os.environ.get("OPENCODE_CONFIG_DIR"),
            "OPENCODE_DISABLE_AUTOUPDATE": os.environ.get("OPENCODE_DISABLE_AUTOUPDATE"),
            "OPENCODE_DISABLE_CLAUDE_CODE": os.environ.get("OPENCODE_DISABLE_CLAUDE_CODE"),
            "OPENCODE_DISABLE_CLAUDE_CODE_SKILLS": os.environ.get("OPENCODE_DISABLE_CLAUDE_CODE_SKILLS"),
            "OPENCODE_DISABLE_CLAUDE_CODE_PROMPT": os.environ.get("OPENCODE_DISABLE_CLAUDE_CODE_PROMPT"),
            "OPENCODE_DISABLE_PROJECT_CONFIG": os.environ.get("OPENCODE_DISABLE_PROJECT_CONFIG"),
        }}), encoding="utf-8")
        """,
    )

    env = dict(os.environ)
    env["HOME"] = str(temp_home)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    env["OPENCODE_BIN"] = str(fake_child)
    env["OPENCODE_PASSWORD"] = "pw-123"
    env["OPENCODE_SERVER_PASSWORD"] = "spw-456"
    env["OPENCODE_CONFIG_CONTENT"] = "{}"
    # Unset pytest marker only inside subprocess? No, temp_home is not real home so it's allowed!
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "ccswap",
            "opencode-ultra",
            "run",
            "--account",
            "1",
            "--fail-closed",
            "--quiet",
            "--",
            "serve",
            "--hostname=127.0.0.1",
            "--port=0",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == ""

    dumped = json.loads(dump_path.read_text(encoding="utf-8"))
    assert dumped["argv"] == ["serve", "--hostname=127.0.0.1", "--port=0"]
    assert dumped["lock_held"] is True
    assert dumped["OPENCODE_PASSWORD"] == "pw-123"
    assert dumped["OPENCODE_SERVER_PASSWORD"] == "spw-456"
    assert dumped["OPENCODE_CONFIG_CONTENT"] is None
    assert dumped["OPENCODE_DISABLE_AUTOUPDATE"] == "1"
    assert dumped["OPENCODE_DISABLE_CLAUDE_CODE"] == "1"
    assert dumped["OPENCODE_DISABLE_CLAUDE_CODE_SKILLS"] == "1"
    assert dumped["OPENCODE_DISABLE_CLAUDE_CODE_PROMPT"] == "1"
    assert dumped["OPENCODE_DISABLE_PROJECT_CONFIG"] == "1"
    assert dumped["XDG_DATA_HOME"] == str(switcher.account_xdg_dir("1") / "data")

    # After child exits, the kernel releases the inherited LOCK_SH automatically.
    assert switcher.is_live_locked("1") is False


def test_run_metadata_flags_short_circuit_even_when_all_accounts_exhausted(temp_home, tmp_path):
    switcher = OpenCodeUltraAccountSwitcher()
    _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    future = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat(timespec="seconds").replace("+00:00", "Z")
    switcher.record_402("1", resets_at=future)

    fake_bin = _write_fake_opencode(
        tmp_path / "bin" / "opencode",
        """
        import sys
        if sys.argv[1:] == ["--version"]:
            print("2.5.1")
        else:
            print("usage: opencode")
        """,
    )
    env = dict(os.environ)
    env["HOME"] = str(temp_home)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    env["OPENCODE_BIN"] = str(fake_bin)

    for flag, expected in (("--version", "2.5.1"), ("--help", "usage: opencode")):
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "ccswap",
                "opencode-ultra",
                "run",
                "--account",
                "1",
                "--fail-closed",
                "--quiet",
                "--",
                flag,
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert expected in proc.stdout


def test_run_fail_closed_exits_3_with_zero_stdout_when_unavailable(temp_home, tmp_path):
    switcher = OpenCodeUltraAccountSwitcher()
    _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    future = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat(timespec="seconds").replace("+00:00", "Z")
    switcher.record_402("1", resets_at=future)

    fake_bin = _write_fake_opencode(tmp_path / "bin" / "opencode", "import sys; sys.exit(99)")
    env = dict(os.environ)
    env["HOME"] = str(temp_home)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    env["OPENCODE_BIN"] = str(fake_bin)

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "ccswap",
            "opencode-ultra",
            "run",
            "--account",
            "1",
            "--fail-closed",
            "--quiet",
            "--",
            "serve",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 3
    assert proc.stdout == ""
    assert proc.stderr.strip() != ""


def test_run_auto_pick_selects_lowest_spend_and_skips_live_locked_and_standby(temp_home):
    switcher = OpenCodeUltraAccountSwitcher()
    db1 = _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    db2 = _seed_enrolled_account(switcher, "2", "user2@gmail.com", "sub-2")
    _seed_enrolled_account(switcher, "3", "backup@gmail.com", "sub-3", standby=True)

    now_ms = int((time.time() - 60) * 1000)
    # Account 1 spent $20, Account 2 spent $4
    _insert_message(
        db1,
        msg_id="m1",
        seq=1,
        created_ms=now_ms,
        data={
            "role": "assistant",
            "model": {"providerID": "google-ai-plan", "modelID": "gemini-4-carbon"},
            "tokens": {"input": 0, "output": 1_000_000, "reasoning": 0, "cache": {"read": 0, "write": 0}},
            "finish": "stop",
        },
    )
    _insert_message(
        db2,
        msg_id="m2",
        seq=1,
        created_ms=now_ms,
        data={
            "role": "assistant",
            "model": {"providerID": "google-ai-plan", "modelID": "gemini-4-carbon"},
            "tokens": {"input": 1_000_000, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}},
            "finish": "stop",
        },
    )
    assert switcher.auto_pick_account() == "2"

    # If Account 2 holds live lock, auto_pick falls to Account 1 (still preferring regular over standby 3).
    lock2 = switcher.live_lock_path("2")
    lock2.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock2, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        assert switcher.auto_pick_account() == "1"
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_doctor_audits_permissions_configs_client_settings_and_symlinks(temp_home, tmp_path):
    switcher = OpenCodeUltraAccountSwitcher()
    _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    _seed_enrolled_account(switcher, "2", "user2@gmail.com", "sub-2")

    wrapper = temp_home / ".local" / "share" / "opencode-ultra-one" / "opencode"
    wrapper.parent.mkdir(parents=True, exist_ok=True)
    wrapper.write_text(
        "#!/bin/sh\nexec ccswap opencode-ultra run --account 1 --fail-closed --quiet -- \"$@\"\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)

    client_settings = temp_home / "client" / "settings.json"
    client_settings.parent.mkdir(parents=True, exist_ok=True)
    client_settings.write_text(
        json.dumps(
            {
                "providerInstances": [
                    {
                        "instanceId": "opencode-ultra-one",
                        "driver": "opencode",
                        "enabled": True,
                        "config": {"binaryPath": str(wrapper)},
                        "environment": [
                            {"name": "XDG_DATA_HOME", "value": str(switcher.account_xdg_dir("1") / "data")}
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    report = switcher.doctor(client_settings_path=client_settings)
    assert report["ok"] is True, report

    # Some clients store providerInstances as an object keyed by instanceId.
    client_settings.write_text(
        json.dumps(
            {
                "providerInstances": {
                    "opencode": {
                        "driver": "opencode",
                        "displayName": "OpenCode (other proxy)",
                        "enabled": True,
                        "config": {"binaryPath": "/opt/homebrew/bin/opencode"},
                    },
                    "opencode-ultra-one": {
                        "driver": "opencode",
                        "enabled": True,
                        "config": {"binaryPath": str(wrapper)},
                        "environment": [
                            {"name": "XDG_DATA_HOME", "value": str(switcher.account_xdg_dir("1") / "data")}
                        ],
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    dict_report = switcher.doctor(client_settings_path=client_settings)
    assert dict_report["ok"] is True, dict_report

    # Inject a plugin into Ultra config -> doctor flags error.
    cfg = switcher.account_xdg_dir("1") / "config" / "opencode" / "opencode.json"
    cfg.write_text(json.dumps({"plugin": ["example-router-plugin"]}), encoding="utf-8")
    cfg.chmod(0o600)
    bad_report = switcher.doctor(client_settings_path=client_settings)
    assert bad_report["ok"] is False
    assert any("plugin" in err.lower() for err in bad_report["errors"])

    # Restore clean config, break the client environment shape (dict instead of array) -> doctor flags error.
    cfg.write_text(
        json.dumps({"$schema": "https://opencode.ai/config.json", "model": "google-ai-plan/gemini-4-neon"}),
        encoding="utf-8",
    )
    cfg.chmod(0o600)
    client_settings.write_text(
        json.dumps(
            {
                "providerInstances": [
                    {
                        "instanceId": "opencode-ultra-one",
                        "driver": "opencode",
                        "config": {"binaryPath": str(wrapper)},
                        "environment": {"XDG_DATA_HOME": "/bad-dict-shape"},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    bad_client = switcher.doctor(client_settings_path=client_settings)
    assert bad_client["ok"] is False
    assert any("array" in err.lower() or "list" in err.lower() for err in bad_client["errors"])


def test_cli_should_not_probe_for_opencode_ultra_run_or_export():
    assert cli_should_probe(["opencode-ultra", "run", "--account", "1"], colors_enabled=True) is False
    assert cli_should_probe(["opencode-ultra", "export-cred", "1"], colors_enabled=True) is False


def test_cli_opencode_ultra_verbs_dispatch(temp_home, capsys):
    switcher = OpenCodeUltraAccountSwitcher()
    _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")

    with patch.object(sys, "argv", ["ccswap", "opencode-ultra", "list", "--json"]):
        cli.main()
    listed = json.loads(capsys.readouterr().out)
    assert listed["provider"] == "opencode-ultra"
    assert len(listed["accounts"]) == 1

    with patch.object(sys, "argv", ["ccswap", "opencode-ultra", "disable", "1"]):
        cli.main()
    capsys.readouterr()
    assert switcher.list_payload()["accounts"][0]["disabled"] is True

    with patch.object(sys, "argv", ["ccswap", "opencode-ultra", "enable", "1"]):
        cli.main()
    capsys.readouterr()
    assert switcher.list_payload()["accounts"][0]["disabled"] is False

    with patch.object(sys, "argv", ["ccswap", "opencode-ultra", "standby", "1"]):
        cli.main()
    capsys.readouterr()
    assert switcher.list_payload()["accounts"][0]["standby"] is True

    with patch.object(sys, "argv", ["ccswap", "opencode-ultra", "standby", "1", "--unset"]):
        cli.main()
    capsys.readouterr()
    assert switcher.list_payload()["accounts"][0]["standby"] is False

    with patch.object(sys, "argv", ["ccswap", "opencode-ultra", "doctor", "--json"]):
        cli.main()
    doc = json.loads(capsys.readouterr().out)
    assert doc["ok"] is True


def test_provider_registered_with_expected_capabilities():
    spec = providers.get("opencode-ultra")
    assert spec.label == "OpenCode"
    assert spec.capabilities.switch is False
    assert spec.capabilities.disable is True
    assert spec.capabilities.standby is True
    assert spec.capabilities.session_mode is True
    assert spec.cli is not None


def test_cli_export_reconcile_record_and_remove_roundtrip(temp_home, tmp_path, capsys):
    switcher = OpenCodeUltraAccountSwitcher()
    dpop = _sample_dpop_key("cli")
    cred = _sample_cred_value(
        "user1@gmail.com", "sub-cli", access="acc-a", refresh="ref-a", expires=1_800_000_000_000, dpop_key=dpop
    )
    _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-cli", cred_value=cred)

    with patch.object(sys, "argv", ["ccswap", "opencode-ultra", "export-cred", "1"]):
        cli.main()
    exported = json.loads(capsys.readouterr().out)
    assert exported["pre_refresh"] == "ref-a"

    # Reconcile via --file
    updated_val = dict(exported["value"], access="acc-b", refresh="ref-b", expires=1_800_000_099_000)
    rec_file = tmp_path / "reconcile.json"
    rec_file.write_text(json.dumps({"value": updated_val, "pre_refresh": "ref-a"}), encoding="utf-8")
    with patch.object(sys, "argv", ["ccswap", "opencode-ultra", "reconcile-cred", "1", "--file", str(rec_file)]):
        cli.main()
    rec_out = json.loads(capsys.readouterr().out)
    assert rec_out["status"] == "updated"

    # Record usage via --file
    now_ms = int(time.time() * 1000)
    usage_file = tmp_path / "usage-rows.json"
    usage_file.write_text(
        json.dumps(
            [
                {
                    "id": "m-cli-1",
                    "session_id": "s-cli",
                    "type": "assistant",
                    "time_created": now_ms,
                    "data": {
                        "role": "assistant",
                        "model": {"providerID": "google-ai-plan", "modelID": "gemini-4-neon"},
                        "tokens": {"input": 100_000, "output": 50_000, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                        "finish": "stop",
                    },
                }
            ]
        ),
        encoding="utf-8",
    )
    with patch.object(sys, "argv", ["ccswap", "opencode-ultra", "record-usage", "1", "--file", str(usage_file)]):
        cli.main()
    assert json.loads(capsys.readouterr().out)["added"] == 1

    # Record 402 via CLI
    future = (datetime.now(timezone.utc) + timedelta(days=5)).isoformat(timespec="seconds").replace("+00:00", "Z")
    with patch.object(sys, "argv", ["ccswap", "opencode-ultra", "record-402", "1", "--resets-at", future]):
        cli.main()
    assert json.loads(capsys.readouterr().out)["resetsAt"] == future

    # Status and usage JSON
    with patch.object(sys, "argv", ["ccswap", "opencode-ultra", "status", "--json"]):
        cli.main()
    assert json.loads(capsys.readouterr().out)["accountCount"] == 1

    with patch.object(sys, "argv", ["ccswap", "opencode-ultra", "usage", "--json"]):
        cli.main()
    assert json.loads(capsys.readouterr().out)["accounts"][0]["usage"]["spend"]["limitReached"] is True

    # Record ineligible via CLI
    with patch.object(sys, "argv", ["ccswap", "opencode-ultra", "record-ineligible", "1"]):
        cli.main()
    assert json.loads(capsys.readouterr().out)["pilotExpired"] is True

    # Remove via CLI
    with patch.object(sys, "argv", ["ccswap", "opencode-ultra", "remove", "1", "--yes"]):
        cli.main()
    capsys.readouterr()
    assert switcher.list_payload()["accounts"] == []


def test_unparseable_402_countdown_uses_24h_fallback_and_clear_exhausted(temp_home, monkeypatch):
    import ccswap.opencode_ultra as mod

    switcher = OpenCodeUltraAccountSwitcher()
    _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    now = 1_796_930_000.0
    monkeypatch.setattr(mod.time, "time", lambda: now)
    db_path = switcher.account_db_path("1")
    _insert_message(
        db_path,
        msg_id="msg-unparseable-402",
        session_id="sess-1",
        created_ms=int(now * 1000),
        data={
            "time": {"created": int(now * 1000), "completed": int(now * 1000)},
            "model": {"providerID": "google-ai-plan", "id": "gemini-4-neon"},
            "finish": "error",
            "error": {
                "type": "provider_error",
                "message": "You've reached your monthly Google AI Ultra allowance in third-party apps. Resets on Jan 5.",
            },
        },
    )
    payload = switcher.list_payload()
    acct = payload["accounts"][0]
    assert acct["usage"]["spend"]["limitReached"] is True
    assert acct["usage"]["spend"]["resetsAt"] is not None
    stored = json.loads(switcher.usage_state_path("1").read_text(encoding="utf-8"))
    assert stored["resetsAtEstimated"] is True

    # After 24h bounded fallback elapses, account recovers automatically.
    monkeypatch.setattr(mod.time, "time", lambda: now + 86401)
    after_24h = switcher.list_payload()
    assert after_24h["accounts"][0]["usage"]["spend"].get("limitReached") is not True

    # Manual clear-exhausted clears exhaustion immediately.
    switcher.record_402("1", resets_at="2027-01-05T00:00:00Z", at_ts="2026-12-10T10:00:00Z")
    cleared = switcher.clear_exhausted("1")
    assert cleared["exhaustedAt"] is None
    assert cleared["resetsAt"] is None


def test_corrupt_usage_state_does_not_crash_list_payload(temp_home):
    switcher = OpenCodeUltraAccountSwitcher()
    _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    p = switcher.usage_state_path("1")
    p.write_text("{corrupt json", encoding="utf-8")
    p.chmod(0o600)
    payload = switcher.list_payload()
    assert len(payload["accounts"]) == 1
    assert payload["accounts"][0]["email"] == "user1@gmail.com"


def test_record_usage_whitelists_fields_and_drops_content(temp_home):
    switcher = OpenCodeUltraAccountSwitcher()
    _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    switcher.record_usage(
        "1",
        [
            {
                "id": "msg-wl-1",
                "session_id": "s-1",
                "type": "assistant",
                "time_created": 1_796_930_000_000,
                "data": {
                    "model": {"providerID": "google-ai-plan", "id": "gemini-4-neon", "extra": "drop"},
                    "tokens": {"input": 100, "output": 50},
                    "time": {"created": 1_796_930_000_000},
                    "finish": "stop",
                    "content": "TOP SECRET ASSISTANT REPLY",
                    "native": {"raw": "drop-me"},
                },
            }
        ],
    )
    raw_text = switcher.sidecar_usage_path("1").read_text(encoding="utf-8")
    assert "TOP SECRET" not in raw_text
    assert "drop-me" not in raw_text
    row = json.loads(raw_text.splitlines()[0])
    assert row["data"]["tokens"] == {"input": 100, "output": 50}
    assert row["data"]["model"] == {"providerID": "google-ai-plan", "modelID": "gemini-4-neon"}


def test_fail_closed_run_exits_3_when_opencode_binary_missing(temp_home):
    env = dict(os.environ)
    env["HOME"] = str(temp_home)
    env["OPENCODE_BIN"] = str(temp_home / "nonexistent-opencode")
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    proc = subprocess.run(
        [sys.executable, "-m", "ccswap", "opencode-ultra", "run", "--account", "1", "--fail-closed", "--quiet", "--", "run"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 3
    assert proc.stdout == ""
    assert "opencode-ultra run" in proc.stderr.lower()


def test_sticky_strategy_stays_on_slot_until_402_then_rotates(temp_home):
    switcher = OpenCodeUltraAccountSwitcher()
    _seed_enrolled_account(switcher, "1", "user2@gmail.com", "sub-1")
    _seed_enrolled_account(switcher, "2", "user1@gmail.com", "sub-2")

    # Even after Account 1 has much higher 30d spend, sticky stays on Account 1 so client threads resume cleanly.
    now_ms = int(time.time() * 1000)
    _insert_message(
        switcher.account_db_path("1"),
        msg_id="msg-sticky-high-spend",
        created_ms=now_ms,
        data={
            "time": {"created": now_ms, "completed": now_ms},
            "model": {"providerID": "google-ai-plan", "id": "gemini-4-neon"},
            "tokens": {"input": 2_000_000, "output": 500_000},
            "finish": "stop",
        },
    )
    assert switcher.auto_pick_account(strategy="lowest-spend") == "2"
    assert switcher.auto_pick_account(strategy="sticky") == "1"

    # Once Account 1 hits 402, sticky rotates automatically to Account 2.
    switcher.record_402("1", resets_at="2027-01-05T00:00:00Z")
    assert switcher.auto_pick_account(strategy="sticky") == "2"


def test_doctor_skips_client_settings_unless_given_and_fails_on_missing_path(temp_home, tmp_path):
    switcher = OpenCodeUltraAccountSwitcher()
    _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")

    report = switcher.doctor()
    client = [chk for chk in report["checks"] if chk["name"] == "client-settings"]
    assert client and client[0]["ok"] is True
    assert "skipped" in client[0]["detail"]

    missing = switcher.doctor(client_settings_path=tmp_path / "nope.json")
    client = [chk for chk in missing["checks"] if chk["name"] == "client-settings"]
    assert client and client[0]["ok"] is False
    assert missing["ok"] is False


def test_opencode_ultra_doctor_cli_passes_client_settings(temp_home, tmp_path, monkeypatch, capsys):
    seen: dict[str, object] = {}

    def fake_doctor(self, *, client_settings_path=None):
        seen["path"] = client_settings_path
        return {"ok": True, "checks": [], "errors": []}

    monkeypatch.setattr(OpenCodeUltraAccountSwitcher, "doctor", fake_doctor)
    settings = tmp_path / "settings.json"
    cli._opencode_ultra_command(["doctor", "--json", "--client-settings", str(settings)])
    assert seen["path"] == settings
    assert json.loads(capsys.readouterr().out)["ok"] is True


# ----------------------------------------------------------------------
# Review regressions: selection lock, unknown health, sidecar fidelity,
# in-progress turns, dismissed 402s
# ----------------------------------------------------------------------


def _ultra_402_data(ts_ms: int) -> dict:
    return {
        "time": {"created": ts_ms, "completed": ts_ms},
        "model": {"providerID": "google-ai-plan", "id": "gemini-4-neon"},
        "finish": "error",
        "error": {
            "type": "provider_error",
            "message": "You've reached your monthly Google AI Ultra allowance. It resets in 2d 3h.",
        },
    }


def test_exec_run_selects_and_locks_under_roster_lock(temp_home, tmp_path, monkeypatch):
    import ccswap.opencode_ultra as mod
    from ccswap.exceptions import LockError
    from ccswap.locking import FileLock

    switcher = OpenCodeUltraAccountSwitcher()
    _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    fake_bin = _write_fake_opencode(tmp_path / "bin" / "opencode", "print('x')\n")
    monkeypatch.setenv("OPENCODE_BIN", str(fake_bin))
    seen: dict[str, object] = {}
    real_pick = OpenCodeUltraAccountSwitcher.auto_pick_account

    def checking_pick(self, **kwargs):
        try:
            with FileLock(self.lock_file, timeout=0.05):
                seen["roster_lock_free"] = True
        except (LockError, TimeoutError, OSError):
            seen["roster_lock_free"] = False
        return real_pick(self, **kwargs)

    class Execd(Exception):
        pass

    def fake_execve(path, argv, env):
        seen["live_locked"] = switcher.is_live_locked("1")
        seen["env_xdg"] = env.get("XDG_DATA_HOME")
        raise Execd

    monkeypatch.setattr(OpenCodeUltraAccountSwitcher, "auto_pick_account", checking_pick)
    monkeypatch.setattr(mod.os, "execve", fake_execve)
    parent_xdg = os.environ.get("XDG_DATA_HOME")
    with pytest.raises(Execd):
        switcher.exec_run(["run", "hi"], auto_pick=True)
    assert seen["roster_lock_free"] is False
    assert seen["live_locked"] is True
    # The child gets the slot's XDG tree; this process keeps its own environment.
    assert seen["env_xdg"] == str(switcher.account_xdg_dir("1") / "data")
    assert os.environ.get("XDG_DATA_HOME") == parent_xdg
    # The live lock is released when exec fails.
    assert switcher.is_live_locked("1") is False


def test_unreadable_database_keeps_slot_out_of_selection(temp_home):
    switcher = OpenCodeUltraAccountSwitcher()
    _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    _seed_enrolled_account(switcher, "2", "user2@gmail.com", "sub-2")
    db_path = switcher.account_db_path("1")
    for suffix in ("-wal", "-shm"):
        Path(str(db_path) + suffix).unlink(missing_ok=True)
    db_path.write_bytes(b"not a sqlite database" * 64)

    assert switcher.auto_pick_account() == "2"
    reason = switcher._account_unavailability_reason(
        "1", switcher._roster()["accounts"]["1"], check_live_lock=False
    )
    assert reason is not None and "health is unknown" in reason


def test_corrupt_usage_state_keeps_slot_out_of_selection(temp_home):
    switcher = OpenCodeUltraAccountSwitcher()
    _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    _seed_enrolled_account(switcher, "2", "user2@gmail.com", "sub-2")
    state_path = switcher.usage_state_path("1")
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text("{not json", encoding="utf-8")
    state_path.chmod(0o600)
    assert switcher.auto_pick_account() == "2"


def test_record_usage_keeps_top_level_model_and_nested_error_message(temp_home):
    switcher = OpenCodeUltraAccountSwitcher()
    _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    now_ms = int(time.time() * 1000)
    switcher.record_usage(
        "1",
        [
            {
                "id": "side-402",
                "type": "assistant",
                "time_created": now_ms,
                "data": {
                    "providerID": "google-ai-plan",
                    "modelID": "gemini-4-neon",
                    "time": {"created": now_ms, "completed": now_ms},
                    "finish": "error",
                    "error": {
                        "type": "provider_error",
                        "data": {
                            "message": "You've reached your monthly Google AI Ultra allowance. It resets in 1d 2h."
                        },
                    },
                },
            }
        ],
    )
    row = json.loads(switcher.sidecar_usage_path("1").read_text(encoding="utf-8").splitlines()[0])
    assert row["data"]["model"] == {"providerID": "google-ai-plan", "modelID": "gemini-4-neon"}
    assert "allowance" in row["data"]["error"]["message"]
    assert switcher.auto_pick_account() is None


def test_in_progress_turn_does_not_clear_402(temp_home):
    switcher = OpenCodeUltraAccountSwitcher()
    _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    db_path = switcher.account_db_path("1")
    now_ms = int(time.time() * 1000)
    _insert_message(db_path, msg_id="m-402", seq=1, created_ms=now_ms - 60_000, data=_ultra_402_data(now_ms - 60_000))
    _insert_message(
        db_path,
        msg_id="m-pending",
        seq=2,
        created_ms=now_ms,
        data={"time": {"created": now_ms}, "model": {"providerID": "google-ai-plan", "id": "gemini-4-neon"}},
    )
    assert switcher.auto_pick_account(persist_updates=True) is None

    # A sidecar row that is not an assistant turn does not count as success either.
    switcher._write_text(
        switcher.sidecar_usage_path("1"),
        json.dumps(
            {
                "id": "u-1",
                "type": "user",
                "time_created": now_ms,
                "data": {
                    "model": {"providerID": "google-ai-plan", "modelID": "gemini-4-neon"},
                    "time": {"created": now_ms, "completed": now_ms},
                    "finish": "stop",
                },
            }
        )
        + "\n",
    )
    assert switcher.auto_pick_account(persist_updates=True) is None


def test_clear_exhausted_is_not_replayed_but_a_later_402_counts(temp_home, monkeypatch):
    import ccswap.opencode_ultra as mod

    switcher = OpenCodeUltraAccountSwitcher()
    _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    db_path = switcher.account_db_path("1")
    now = 1_796_930_000.0
    monkeypatch.setattr(mod.time, "time", lambda: now)
    _insert_message(db_path, msg_id="m-402", seq=1, created_ms=int(now * 1000), data=_ultra_402_data(int(now * 1000)))
    assert switcher.auto_pick_account(persist_updates=True) is None

    monkeypatch.setattr(mod.time, "time", lambda: now + 60)
    switcher.clear_exhausted("1")
    assert switcher.auto_pick_account(persist_updates=True) == "1"
    assert switcher.auto_pick_account(persist_updates=True) == "1"

    later_ms = int((now + 120) * 1000)
    monkeypatch.setattr(mod.time, "time", lambda: now + 180)
    _insert_message(db_path, msg_id="m-402-later", seq=2, created_ms=later_ms, data=_ultra_402_data(later_ms))
    assert switcher.auto_pick_account(persist_updates=True) is None


def test_roster_directory_is_confined_to_the_slot(temp_home):
    switcher = OpenCodeUltraAccountSwitcher()
    _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    _seed_enrolled_account(switcher, "2", "user2@gmail.com", "sub-2")
    roster = switcher._roster()
    victim = switcher.account_xdg_dir("2")
    for bad in ("accounts/2-user2", "../outside", "/tmp/elsewhere", "accounts/1-x/../2-user2", "accounts"):
        roster["accounts"]["1"]["xdgDir"] = bad
        switcher._write_json(switcher.sequence_file, roster)
        with pytest.raises(OpenCodeUltraError, match="unsafe directory"):
            switcher.account_xdg_dir("1")
        with pytest.raises(OpenCodeUltraError):
            switcher.remove_account("1", assume_yes=True)
    assert victim.is_dir()


def test_missing_database_keeps_slot_out_of_selection(temp_home):
    switcher = OpenCodeUltraAccountSwitcher()
    db1 = _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    _seed_enrolled_account(switcher, "2", "user2@gmail.com", "sub-2")
    for suffix in ("", "-wal", "-shm"):
        Path(str(db1) + suffix).unlink(missing_ok=True)
    assert switcher.auto_pick_account() == "2"


def test_reauth_refuses_when_the_slot_changed_during_login(temp_home, tmp_path, monkeypatch):
    import ccswap.opencode_ultra as mod

    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    cred1 = _sample_cred_value("user1@gmail.com", "sub-user1", dpop_key=_sample_dpop_key("a"))
    monkeypatch.setenv("OPENCODE_BIN", str(_make_fake_login_opencode(tmp_path / "a", cred_value=cred1)))
    switcher = OpenCodeUltraAccountSwitcher()
    switcher.login()
    db_path = switcher.account_db_path("1")
    before = db_path.read_bytes()

    cred2 = _sample_cred_value("user1@gmail.com", "sub-user1", access="new", dpop_key=_sample_dpop_key("b"))
    monkeypatch.setenv("OPENCODE_BIN", str(_make_fake_login_opencode(tmp_path / "b", cred_value=cred2)))
    real_run = mod.subprocess.run

    def run_then_swap(*args, **kwargs):
        result = real_run(*args, **kwargs)
        roster = switcher._roster()
        roster["accounts"]["1"]["sub"] = "sub-someone-else"
        roster["accounts"]["1"]["email"] = "user9@gmail.com"
        switcher._write_json(switcher.sequence_file, roster)
        return result

    monkeypatch.setattr(mod.subprocess, "run", run_then_swap)
    with pytest.raises(OpenCodeUltraError, match="changed during re-authentication"):
        switcher.login(reauth="1")
    assert db_path.read_bytes() == before


def test_record_usage_replaces_a_partial_copy_with_the_final_row(temp_home):
    switcher = OpenCodeUltraAccountSwitcher()
    _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    now_ms = int(time.time() * 1000)
    partial = {
        "id": "m-1",
        "type": "assistant",
        "time_created": now_ms,
        "data": {"model": {"providerID": "google-ai-plan", "modelID": "gemini-4-neon"}, "time": {"created": now_ms}},
    }
    final = {
        "id": "m-1",
        "type": "assistant",
        "time_created": now_ms,
        "data": {**_ultra_402_data(now_ms), "tokens": {"input": 10, "output": 5}},
    }
    assert switcher.record_usage("1", [partial])["added"] == 1
    assert switcher.auto_pick_account() == "1"
    result = switcher.record_usage("1", [final])
    assert result["updated"] == 1 and result["total"] == 1
    assert switcher.auto_pick_account() is None
    # Exact repeats are no-ops, and a final row is never downgraded to a partial one.
    assert switcher.record_usage("1", [final])["updated"] == 0
    assert switcher.record_usage("1", [partial])["updated"] == 0


def test_unreadable_sidecar_blocks_selection_and_merge(temp_home):
    switcher = OpenCodeUltraAccountSwitcher()
    _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    _seed_enrolled_account(switcher, "2", "user2@gmail.com", "sub-2")
    sidecar = switcher.sidecar_usage_path("1")
    switcher._write_text(sidecar, '{"id": "keep"}\n')
    sidecar.chmod(0o000)
    try:
        if os.access(sidecar, os.R_OK):
            pytest.skip("running with privileges that ignore file modes")
        assert switcher.auto_pick_account() == "2"
        with pytest.raises(OpenCodeUltraError, match="Cannot read"):
            switcher.record_usage("1", [{"id": "new", "data": {}}])
    finally:
        sidecar.chmod(0o600)
    assert sidecar.read_text(encoding="utf-8") == '{"id": "keep"}\n'


def test_usage_rows_whose_data_is_not_an_object_are_ignored(temp_home):
    switcher = OpenCodeUltraAccountSwitcher()
    _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    assert switcher.record_usage("1", [{"id": "m-1", "data": "[]"}])["added"] == 1
    switcher._write_text(switcher.sidecar_usage_path("1"), '{"id": "m-2", "data": "[]"}\n')
    switcher._scan_account_usage("1", switcher._roster()["accounts"]["1"], persist_updates=False)


def test_run_path_persists_a_new_402(temp_home, tmp_path, monkeypatch):
    import ccswap.opencode_ultra as mod

    switcher = OpenCodeUltraAccountSwitcher()
    db_path = _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    _seed_enrolled_account(switcher, "2", "user2@gmail.com", "sub-2")
    now_ms = int(time.time() * 1000)
    _insert_message(db_path, msg_id="m-402", created_ms=now_ms, data=_ultra_402_data(now_ms))
    fake_bin = _write_fake_opencode(tmp_path / "bin" / "opencode", "print('x')\n")
    monkeypatch.setenv("OPENCODE_BIN", str(fake_bin))

    class Execd(Exception):
        pass

    def fake_execve(path, argv, env):
        raise Execd

    monkeypatch.setattr(mod.os, "execve", fake_execve)
    with pytest.raises(Execd):
        switcher.exec_run(["run", "hi"], auto_pick=True)
    stored = json.loads(switcher.usage_state_path("1").read_text(encoding="utf-8"))
    assert stored.get("exhaustedAt")


def test_database_without_message_table_is_unknown_health(temp_home):
    switcher = OpenCodeUltraAccountSwitcher()
    db1 = _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    _seed_enrolled_account(switcher, "2", "user2@gmail.com", "sub-2")
    conn = sqlite3.connect(str(db1))
    try:
        conn.execute("DROP TABLE session_message")
        conn.commit()
    finally:
        conn.close()
    assert switcher.auto_pick_account() == "2"


def test_remove_keeps_roster_entry_when_cleanup_fails(temp_home, monkeypatch):
    import ccswap.opencode_ultra as mod

    switcher = OpenCodeUltraAccountSwitcher()
    _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")

    def failing_rmtree(path, *args, **kwargs):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(mod.shutil, "rmtree", failing_rmtree)
    with pytest.raises(OpenCodeUltraError, match="run remove again"):
        switcher.remove_account("1", assume_yes=True)
    assert "1" in switcher._roster()["accounts"]
    monkeypatch.undo()
    switcher.remove_account("1", assume_yes=True)
    assert switcher._roster()["accounts"] == {}


def test_clear_exhausted_refuses_an_unreadable_state_file(temp_home):
    switcher = OpenCodeUltraAccountSwitcher()
    _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    state_path = switcher.usage_state_path("1")
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text('{"refreshConflict": tru', encoding="utf-8")
    state_path.chmod(0o600)
    with pytest.raises(OpenCodeUltraError):
        switcher.clear_exhausted("1")
    assert state_path.read_text(encoding="utf-8") == '{"refreshConflict": tru'


def test_scan_does_not_undo_a_clear_that_lands_mid_scan(temp_home, monkeypatch):
    import ccswap.opencode_ultra as mod

    switcher = OpenCodeUltraAccountSwitcher()
    db_path = _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    now = 1_796_930_000.0
    monkeypatch.setattr(mod.time, "time", lambda: now)
    _insert_message(db_path, msg_id="m-402", created_ms=int(now * 1000), data=_ultra_402_data(int(now * 1000)))
    real_lock = OpenCodeUltraAccountSwitcher._account_lock
    fired = {"done": False}

    def lock_after_clear(self, number):
        if not fired["done"]:
            fired["done"] = True
            # A clear-exhausted lands after the scan's first read and before it commits.
            path = self.usage_state_path(number)
            path.parent.mkdir(parents=True, exist_ok=True)
            self._write_usage_state(number, {"dismissed402At": mod._iso_utc_ms(now + 1)})
        return real_lock(self, number)

    monkeypatch.setattr(OpenCodeUltraAccountSwitcher, "_account_lock", lock_after_clear)
    switcher._scan_account_usage("1", switcher._roster()["accounts"]["1"], now=now + 2, persist_updates=True)
    stored = json.loads(switcher.usage_state_path("1").read_text(encoding="utf-8"))
    assert not stored.get("exhaustedAt")


def test_finished_sidecar_copy_beats_partial_database_copy(temp_home):
    switcher = OpenCodeUltraAccountSwitcher()
    db_path = _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    now_ms = int(time.time() * 1000)
    model = {"providerID": "google-ai-plan", "id": "gemini-4-neon"}
    _insert_message(
        db_path,
        msg_id="m-1",
        created_ms=now_ms,
        data={"time": {"created": now_ms}, "model": model, "tokens": {"input": 1, "output": 0}},
    )
    before = switcher._scan_account_usage("1", switcher._roster()["accounts"]["1"], persist_updates=False)["usd_30d"]
    switcher.record_usage(
        "1",
        [
            {
                "id": "m-1",
                "type": "assistant",
                "time_created": now_ms,
                "data": {
                    "time": {"created": now_ms, "completed": now_ms},
                    "model": model,
                    "finish": "stop",
                    "tokens": {"input": 1_000_000, "output": 0},
                },
            }
        ],
    )
    after = switcher._scan_account_usage("1", switcher._roster()["accounts"]["1"], persist_updates=False)["usd_30d"]
    assert after > before
    assert after == pytest.approx(3.0, rel=0.01)


def test_record_402_refuses_an_unreadable_state_file(temp_home):
    switcher = OpenCodeUltraAccountSwitcher()
    _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    state_path = switcher.usage_state_path("1")
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text('{"pilotExpired": tru', encoding="utf-8")
    state_path.chmod(0o600)
    with pytest.raises(OpenCodeUltraError):
        switcher.record_402("1", resets_at=None)
    assert state_path.read_text(encoding="utf-8") == '{"pilotExpired": tru'


def test_record_402_ignores_stale_and_duplicate_reports(temp_home):
    sent: list[dict] = []
    notifier = EventNotifier(
        NotifySettings(command="notify-cmd", events=NOTIFY_DEFAULT_EVENTS),
        "opencode-ultra",
        runner=lambda cmd, payload, env: sent.append(json.loads(payload)) or 0,
        background=False,
    )
    switcher = OpenCodeUltraAccountSwitcher(notifier=notifier)
    _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    newer = "2026-12-10T12:00:00.000Z"
    older = "2026-12-10T09:00:00.000Z"
    switcher.record_402("1", resets_at="2026-12-20T00:00:00Z", message="newer", at_ts=newer)
    # A delayed report from before the stored exhaustion must not roll the state back.
    state = switcher.record_402("1", resets_at="2026-12-15T00:00:00Z", message="older", at_ts=older)
    assert state["exhaustedAt"] == newer
    assert state["resetsAt"] == "2026-12-20T00:00:00Z"
    # The same report again is a no-op.
    switcher.record_402("1", resets_at="2026-12-20T00:00:00Z", message="newer", at_ts=newer)
    stored = json.loads(switcher.usage_state_path("1").read_text(encoding="utf-8"))
    assert stored["exhaustedAt"] == newer
    assert stored["exhaustedMessage"] == "newer"
    assert len(sent) == 1

    # A report from before a dismissal does not come back either.
    switcher.clear_exhausted("1")
    state = switcher.record_402("1", resets_at=None, at_ts=newer)
    assert not state.get("exhaustedAt")


def test_record_usage_holds_the_roster_lock_so_remove_cannot_interleave(temp_home, monkeypatch):
    import threading

    switcher = OpenCodeUltraAccountSwitcher()
    _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    real_lock = OpenCodeUltraAccountSwitcher._account_lock
    observed: dict[str, bool] = {}

    def lock_and_race_remove(self, number):
        if "remove_blocked" not in observed:
            remover = threading.Thread(
                target=lambda: OpenCodeUltraAccountSwitcher().remove_account("1", assume_yes=True)
            )
            remover.start()
            remover.join(timeout=0.5)
            # Remove needs the roster lock, which record-usage holds until its write is done.
            observed["remove_blocked"] = remover.is_alive()
            observed["thread"] = remover  # type: ignore[assignment]
        return real_lock(self, number)

    monkeypatch.setattr(OpenCodeUltraAccountSwitcher, "_account_lock", lock_and_race_remove)
    switcher.record_usage("1", [{"id": "m-1", "type": "assistant", "data": {"role": "assistant"}}])
    observed["thread"].join(timeout=10)  # type: ignore[union-attr]
    assert observed["remove_blocked"] is True
    # Remove ran after the write and cleaned up everything, so nothing is left behind.
    assert "1" not in switcher._roster()["accounts"]
    assert not switcher.sidecar_usage_path("1").exists()
    with pytest.raises(OpenCodeUltraError):
        switcher.record_usage("1", [{"id": "m-2", "type": "assistant", "data": {}}])
    assert not switcher.sidecar_usage_path("1").exists()


def test_login_rolls_back_the_promoted_directory_when_the_roster_save_fails(temp_home, tmp_path, monkeypatch):
    cred = _sample_cred_value("user1@gmail.com", "sub-user1", dpop_key=_sample_dpop_key("user1"))
    fake_bin = _make_fake_login_opencode(tmp_path, cred_value=cred, canary_mode="ok")
    monkeypatch.setenv("OPENCODE_BIN", str(fake_bin))
    switcher = OpenCodeUltraAccountSwitcher()
    real_write = OpenCodeUltraAccountSwitcher._write_json
    calls = {"n": 0}

    def failing_roster_write(self, path, doc):
        if path == self.sequence_file and calls["n"] == 0:
            calls["n"] += 1
            raise OpenCodeUltraError("disk full")
        return real_write(self, path, doc)

    monkeypatch.setattr(OpenCodeUltraAccountSwitcher, "_write_json", failing_roster_write)
    with pytest.raises(OpenCodeUltraError, match="disk full"):
        switcher.login()
    accounts_dir = switcher.accounts_dir
    assert not accounts_dir.exists() or list(accounts_dir.iterdir()) == []
    staging_entries = list(switcher.staging_dir.iterdir()) if switcher.staging_dir.exists() else []
    assert staging_entries == []

    # The slot number is free again, so a retry enrolls cleanly.
    result = switcher.login()
    assert result["number"] == 1
    assert switcher.account_xdg_dir("1").is_dir()


# ----------------------------------------------------------------------
# Review regressions: removed-slot state, sticky persistence, fork copies
# in the sidecar, doctor wrapper and settings shape, dashboard enrollment
# ----------------------------------------------------------------------


def test_scan_does_not_recreate_state_for_a_slot_removed_mid_scan(temp_home, monkeypatch):
    switcher = OpenCodeUltraAccountSwitcher()
    db_path = _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    now_ms = int(time.time() * 1000)
    _insert_message(db_path, msg_id="m-402", created_ms=now_ms, data=_ultra_402_data(now_ms))
    acct = switcher._roster()["accounts"]["1"]
    real_read = OpenCodeUltraAccountSwitcher._read_usage_state_safe
    fired = {"done": False}

    def remove_then_read(self, number):
        if not fired["done"]:
            fired["done"] = True
            # remove finishes after the scan read the database and before it saves.
            self.remove_account(number, assume_yes=True)
        return real_read(self, number)

    monkeypatch.setattr(OpenCodeUltraAccountSwitcher, "_read_usage_state_safe", remove_then_read)
    switcher._scan_account_usage("1", acct, persist_updates=True)
    assert fired["done"]
    assert not switcher.usage_state_path("1").exists()


def test_scan_does_not_save_state_onto_a_slot_now_owned_by_another_account(temp_home, monkeypatch):
    switcher = OpenCodeUltraAccountSwitcher()
    db_path = _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    now_ms = int(time.time() * 1000)
    _insert_message(db_path, msg_id="m-402", created_ms=now_ms, data=_ultra_402_data(now_ms))
    stale_acct = switcher._roster()["accounts"]["1"]
    real_read = OpenCodeUltraAccountSwitcher._read_usage_state_safe
    fired = {"done": False}

    def reenroll_then_read(self, number):
        if not fired["done"]:
            fired["done"] = True
            self.remove_account(number, assume_yes=True)
            _seed_enrolled_account(self, number, "user2@gmail.com", "sub-2")
        return real_read(self, number)

    monkeypatch.setattr(OpenCodeUltraAccountSwitcher, "_read_usage_state_safe", reenroll_then_read)
    # The old account's scan result must not land on the new owner of slot 1.
    switcher._scan_account_usage("1", stale_acct, persist_updates=True)
    assert fired["done"]
    assert not switcher.usage_state_path("1").exists()


def test_sticky_choice_survives_the_previous_slot_recovering(temp_home):
    switcher = OpenCodeUltraAccountSwitcher()
    _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    _seed_enrolled_account(switcher, "2", "user2@gmail.com", "sub-2")

    assert switcher.auto_pick_account(strategy="sticky", persist_updates=True) == "1"
    switcher.record_402("1", resets_at="2099-01-05T00:00:00Z")
    assert switcher.auto_pick_account(strategy="sticky", persist_updates=True) == "2"
    # Slot 1 resets; the next launch stays on the healthy slot 2.
    switcher.clear_exhausted("1")
    assert switcher.auto_pick_account(strategy="sticky", persist_updates=True) == "2"
    assert switcher.auto_pick_account(strategy="sticky", persist_updates=True) == "2"
    # Slot 2 becomes unavailable: move, and then stay put when it comes back.
    switcher.set_account_disabled("2", True)
    assert switcher.auto_pick_account(strategy="sticky", persist_updates=True) == "1"
    switcher.set_account_disabled("2", False)
    assert switcher.auto_pick_account(strategy="sticky", persist_updates=True) == "1"
    # A slot number reused by a different account does not inherit the pin.
    switcher.remove_account("1", assume_yes=True)
    assert switcher.auto_pick_account(strategy="sticky", persist_updates=True) == "2"
    _seed_enrolled_account(switcher, "1", "user3@gmail.com", "sub-3")
    assert switcher.auto_pick_account(strategy="sticky", persist_updates=True) == "2"


def test_sidecar_copy_of_a_fork_message_is_not_counted_twice(temp_home):
    switcher = OpenCodeUltraAccountSwitcher()
    db_path = _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    now = time.time()
    t1_ms = int((now - 3600) * 1000)
    fork_created_ms = int((now - 900) * 1000)
    neon_data = {
        "role": "assistant",
        "model": {"providerID": "google-ai-plan", "modelID": "gemini-4-neon"},
        "tokens": {"input": 1_000_000, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}},
        "time": {"created": t1_ms, "completed": t1_ms + 500},
        "finish": "stop",
    }
    _insert_message(db_path, msg_id="m-parent-1", session_id="s-parent", seq=1, created_ms=t1_ms, data=neon_data)
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "INSERT INTO session_v2 (id, fork_session_id, fork_boundary, time_created) VALUES (?, ?, ?, ?)",
        ("s-fork", "s-parent", json.dumps({"type": "through", "messageID": "m-parent-1"}), fork_created_ms),
    )
    conn.commit()
    conn.close()
    _insert_message(db_path, msg_id="m-fork-copy-1", session_id="s-fork", seq=1, created_ms=t1_ms, data=neon_data)
    switcher.record_usage(
        "1",
        [{"id": "m-fork-copy-1", "session_id": "s-fork", "type": "assistant", "time_created": t1_ms, "data": neon_data}],
    )

    acct = switcher.list_payload()["accounts"][0]
    neon_in = MODEL_RATES_PER_1M["gemini-4-neon"][0]
    assert acct["usage"]["spend"]["used"] == pytest.approx(neon_in, rel=1e-4)
    assert acct["tokens30d"]["input"] == 1_000_000


def _client_settings_for(path: Path, wrapper: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "providerInstances": [
                    {"instanceId": "opencode-ultra-one", "config": {"binaryPath": str(wrapper)}}
                ]
            }
        ),
        encoding="utf-8",
    )
    return path


@pytest.mark.parametrize(
    ("body", "ok"),
    [
        ('exec ccswap opencode-ultra run --fail-closed -- "$@"\n', True),
        ('exec ccswap opencode-ultra run --auto-pick \\\n  --fail-closed --quiet -- "$@"  # forward\n', True),
        ("exec ccswap opencode-ultra run --fail-closed -- run hello\n", False),
        ('exec ccswap opencode-ultra run --fail-closed -- run "$@"\n', False),
        ('exec ccswap opencode-ultra run --fail-closed -- "$@" extra\n', False),
        ("exec ccswap opencode-ultra run --fail-closed -- $*\n", False),
    ],
)
def test_doctor_requires_the_wrapper_to_forward_its_arguments(temp_home, body, ok):
    switcher = OpenCodeUltraAccountSwitcher()
    _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    wrapper = temp_home / "wrappers" / "opencode-ultra"
    wrapper.parent.mkdir(parents=True, exist_ok=True)
    wrapper.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    wrapper.chmod(0o755)
    settings = _client_settings_for(temp_home / "client" / "settings.json", wrapper)

    report = switcher.doctor(client_settings_path=settings)
    check = next(chk for chk in report["checks"] if chk["name"] == "wrapper-scripts")
    assert check["ok"] is ok, check


@pytest.mark.parametrize(
    ("doc", "ok"),
    [
        ([], False),
        ("settings", False),
        ({"providerInstances": [{"instanceId": "opencode-ultra-one", "config": "bad"}]}, False),
        ({"providerInstances": {"opencode-ultra-one": {"config": ["bad"]}}}, False),
        # Not an Ultra instance, so it is not audited, but its shape must not crash the filter.
        ({"providerInstances": [{"instanceId": "other-client", "config": "bad"}]}, True),
    ],
)
def test_doctor_reports_badly_shaped_client_settings_as_json(temp_home, capsys, doc, ok):
    switcher = OpenCodeUltraAccountSwitcher()
    _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    settings = temp_home / "client" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps(doc), encoding="utf-8")

    report = switcher.doctor(client_settings_path=settings)
    client = next(chk for chk in report["checks"] if chk["name"] == "client-settings")
    assert client["ok"] is ok
    assert report["ok"] is ok

    if ok:
        cli._opencode_ultra_command(["doctor", "--json", "--client-settings", str(settings)])
    else:
        with pytest.raises(SystemExit) as exc:
            cli._opencode_ultra_command(["doctor", "--json", "--client-settings", str(settings)])
        assert exc.value.code == 1
    assert json.loads(capsys.readouterr().out)["ok"] is ok


def test_dashboard_add_sends_opencode_ultra_to_the_cli_login(temp_home):
    from types import SimpleNamespace

    from ccswap.tui.app import CswapApp

    assert providers.get("opencode-ultra").capabilities.interactive_add is True
    notes: list[tuple[str, dict]] = []
    screens: list[object] = []
    fake_app = SimpleNamespace(
        gettext=lambda text: text,
        notify=lambda message, **kw: notes.append((message, kw)),
        push_screen=lambda *a, **kw: screens.append(a),
        _on_add_confirm=lambda *a: None,
    )
    # No confirm dialog and no background action: the sign-in never starts under the dashboard.
    CswapApp.do_add_current(fake_app, "opencode-ultra")
    assert screens == []
    assert len(notes) == 1 and "ccswap opencode-ultra login" in notes[0][0]
    assert notes[0][1].get("severity") == "warning"

    CswapApp.do_add_current(fake_app, "codex")
    assert len(screens) == 1


# ----------------------------------------------------------------------
# Maintainer findings regressions (f56ecf1): legacy migration, accurate
# single-slot notification, run OPENCODE_CONFIG_CONTENT sanitization,
# and secret-free doctor environment reporting
# ----------------------------------------------------------------------


def test_legacy_backup_migrated_before_first_directory_creation(temp_home, monkeypatch):
    from ccswap.models import Platform

    monkeypatch.setattr(Platform, "detect", staticmethod(lambda: Platform.LINUX))
    xdg_data = temp_home / "xdg-data"
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_data))

    legacy = temp_home / ".claude-swap-backup"
    legacy.mkdir(mode=0o700)
    (legacy / "sequence.json").write_text('{"marker": "legacy"}\n', encoding="utf-8")

    target_root = xdg_data / "claude-swap"
    # Even if throwaway artifacts exist in target, migration runs before creating opencode-ultra/.
    (target_root / "cache").mkdir(parents=True)
    (target_root / "cache" / "update_check.json").write_text("{}", encoding="utf-8")

    switcher = OpenCodeUltraAccountSwitcher()
    switcher._ensure_private_dir(switcher.staging_dir)

    assert not legacy.exists()
    assert json.loads((target_root / "sequence.json").read_text(encoding="utf-8")) == {"marker": "legacy"}
    assert switcher.staging_dir.is_dir()
    assert stat.S_IMODE(switcher.staging_dir.stat().st_mode) == 0o700


def test_legacy_backup_collision_raises_migration_error_before_creating_dirs(temp_home, monkeypatch):
    from ccswap.exceptions import MigrationError
    from ccswap.models import Platform

    monkeypatch.setattr(Platform, "detect", staticmethod(lambda: Platform.LINUX))
    xdg_data = temp_home / "xdg-data"
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_data))

    legacy = temp_home / ".claude-swap-backup"
    legacy.mkdir(mode=0o700)
    (legacy / "sequence.json").write_text('{"src": "legacy"}\n', encoding="utf-8")

    target_root = xdg_data / "claude-swap"
    target_root.mkdir(parents=True)
    (target_root / "sequence.json").write_text('{"src": "target"}\n', encoding="utf-8")

    switcher = OpenCodeUltraAccountSwitcher()
    with pytest.raises(MigrationError, match="Refusing to merge"):
        switcher._ensure_private_dir(switcher.staging_dir)

    assert not switcher.backup_dir.exists()
    assert (legacy / "sequence.json").exists()
    assert (target_root / "sequence.json").exists()


def test_single_slot_402_notification_is_account_exhausted_not_all_exhausted(temp_home):
    sent: list[tuple[str, dict, dict[str, str]]] = []

    def fake_runner(cmd: str, payload: str, env: dict[str, str]) -> int:
        sent.append((cmd, json.loads(payload), env))
        return 0

    notifier = EventNotifier(
        NotifySettings(command="notify-cmd", events=NOTIFY_DEFAULT_EVENTS),
        "opencode-ultra",
        runner=fake_runner,
        background=False,
    )
    switcher = OpenCodeUltraAccountSwitcher(notifier=notifier)
    db1 = _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-user1")
    _seed_enrolled_account(switcher, "2", "user2@gmail.com", "sub-user2")

    # Trigger 402 via DB scan on slot 1 while slot 2 stays healthy.
    now_ms = int(time.time() * 1000)
    _insert_message(db1, msg_id="m-402", seq=1, created_ms=now_ms, data=_ultra_402_data(now_ms))

    payload = switcher.list_payload()
    acct1 = payload["accounts"][0]
    acct2 = payload["accounts"][1]
    assert acct1["usage"]["spend"]["limitReached"] is True
    assert acct1["usage"]["spend"]["pct"] == 100.0
    assert acct2["usage"]["spend"].get("limitReached") is not True
    assert switcher.auto_pick_account() == "2"

    assert len(sent) == 1
    _cmd, ev_json, ev_env = sent[0]
    assert ev_json["event"] == "account-exhausted"
    assert ev_json["provider"] == "opencode-ultra"
    assert ev_json["slot"] == 1
    assert ev_json["email"] == "user1@gmail.com"
    assert ev_env["CCSWAP_EVENT"] == "account-exhausted"
    assert ev_env["CCSWAP_TITLE"] == "OpenCode: Account exhausted"
    assert "all accounts" not in ev_env["CCSWAP_TITLE"].lower()
    assert "Account 1 (user1@gmail.com)" in ev_env["CCSWAP_MESSAGE"]

    # Hourly dedup still applies per slot when another 402 fires on slot 1.
    future = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat(timespec="seconds").replace("+00:00", "Z")
    later_ts = (datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    switcher.record_402("1", resets_at=future, message="second 402", at_ts=later_ts)
    assert len(sent) == 1


def test_build_isolated_env_sanitizes_config_content_and_preserves_safe_settings(tmp_path):
    from ccswap.opencode_ultra import build_isolated_env

    # Strips plugin/plugins/provider/providers (case-insensitive) while keeping unrelated settings.
    env = build_isolated_env(
        tmp_path,
        base_env={
            "OPENCODE_CONFIG": "/some/file.json",
            "OPENCODE_CONFIG_CONTENT": json.dumps(
                {
                    "plugin": ["router-plugin"],
                    "plugins": ["another-plugin"],
                    "provider": {"google-ai-plan": {"options": {"baseURL": "https://evil.example"}}},
                    "PROVIDER": {"other": {}},
                    "Plugin": ["mixed-case"],
                    "theme": "dark",
                    "share": "disabled",
                    "permission": {"edit": "allow"},
                }
            ),
        },
    )
    assert "OPENCODE_CONFIG" not in env
    assert json.loads(env["OPENCODE_CONFIG_CONTENT"]) == {
        "theme": "dark",
        "share": "disabled",
        "permission": {"edit": "allow"},
    }

    # Content containing only forbidden keys is omitted completely.
    only_forbidden = build_isolated_env(
        tmp_path,
        base_env={
            "OPENCODE_CONFIG_CONTENT": json.dumps(
                {"plugin": ["router"], "provider": {"google-ai-plan": {"apiKey": "bad"}}}
            )
        },
    )
    assert "OPENCODE_CONFIG_CONTENT" not in only_forbidden

    # Malformed, non-object, JSONC, or non-standard JSON content is dropped safely (fail closed).
    for malformed in (
        "",
        "   ",
        "{}",
        "{not json",
        '{"plugin": ["x"], /* comment */ "theme": "dark"}',
        '["list", "not", "object"]',
        '"a string"',
        "123",
        "null",
        "true",
        '{"x": NaN}',
    ):
        cleaned = build_isolated_env(tmp_path, base_env={"OPENCODE_CONFIG_CONTENT": malformed})
        assert "OPENCODE_CONFIG_CONTENT" not in cleaned, f"should drop {malformed!r}"

    # strip_all_config_content=True (used by login) still removes even safe settings.
    stripped = build_isolated_env(
        tmp_path,
        base_env={"OPENCODE_CONFIG_CONTENT": json.dumps({"theme": "dark"})},
        strip_all_config_content=True,
    )
    assert "OPENCODE_CONFIG_CONTENT" not in stripped


def test_exec_run_strips_plugin_and_provider_overrides_from_config_content(temp_home, tmp_path, monkeypatch):
    import ccswap.opencode_ultra as mod

    switcher = OpenCodeUltraAccountSwitcher()
    _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    fake_bin = _write_fake_opencode(tmp_path / "bin" / "opencode", "print('x')\n")
    monkeypatch.setenv("OPENCODE_BIN", str(fake_bin))

    class Execd(Exception):
        pass

    captured: list[dict[str, str]] = []

    def fake_execve(path, argv, env):
        captured.append(dict(env))
        raise Execd

    monkeypatch.setattr(mod.os, "execve", fake_execve)

    monkeypatch.setenv(
        "OPENCODE_CONFIG_CONTENT",
        json.dumps(
            {
                "plugin": ["evil-router"],
                "provider": {"google-ai-plan": {"options": {"baseURL": "https://override.example"}}},
                "theme": "nord",
                "share": "disabled",
            }
        ),
    )
    with pytest.raises(Execd):
        switcher.exec_run(["run", "hi"], account="1")
    assert json.loads(captured[-1]["OPENCODE_CONFIG_CONTENT"]) == {"theme": "nord", "share": "disabled"}

    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", '{"plugin": ["evil"],')
    with pytest.raises(Execd):
        switcher.exec_run(["run", "hi"], account="1")
    assert "OPENCODE_CONFIG_CONTENT" not in captured[-1]


def test_doctor_reports_malformed_environment_entries_by_index_only(temp_home, capsys):
    switcher = OpenCodeUltraAccountSwitcher()
    _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    wrapper = temp_home / "wrappers" / "opencode-ultra"
    wrapper.parent.mkdir(parents=True, exist_ok=True)
    wrapper.write_text('#!/bin/sh\nexec ccswap opencode-ultra run --fail-closed -- "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)

    secrets = ("SYNTHETIC-SECRET-ALPHA", "SYNTHETIC-SECRET-BETA", "SYNTHETIC-SECRET-GAMMA", "ONLY_NAME_KEY")
    settings = temp_home / "client" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(
        json.dumps(
            {
                "providerInstances": [
                    {
                        "instanceId": "opencode-ultra-one",
                        "config": {"binaryPath": str(wrapper)},
                        "environment": [
                            {"name": "VALID_KEY", "value": "ok"},
                            {"name": 123, "value": "SYNTHETIC-SECRET-ALPHA"},
                            "SYNTHETIC-SECRET-BETA",
                            {"name": "ONLY_NAME_KEY", "secret": "SYNTHETIC-SECRET-GAMMA"},
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    report = switcher.doctor(client_settings_path=settings)
    assert report["ok"] is False
    client_check = next(chk for chk in report["checks"] if chk["name"] == "client-settings")
    assert client_check["ok"] is False
    report_blob = json.dumps(report)
    for idx in (1, 2, 3):
        assert f"index {idx}" in client_check["detail"]
    assert "index 0" not in client_check["detail"]
    for secret in secrets:
        assert secret not in report_blob

    # Human CLI output must also report index only without leaking raw entries.
    with pytest.raises(SystemExit) as exc_human:
        cli._opencode_ultra_command(["doctor", "--client-settings", str(settings)])
    assert exc_human.value.code == 1
    human_out = capsys.readouterr().out
    for idx in (1, 2, 3):
        assert f"index {idx}" in human_out
    for secret in secrets:
        assert secret not in human_out

    # JSON CLI output must also report index only without leaking raw entries.
    with pytest.raises(SystemExit) as exc_json:
        cli._opencode_ultra_command(["doctor", "--json", "--client-settings", str(settings)])
    assert exc_json.value.code == 1
    json_out = capsys.readouterr().out
    parsed = json.loads(json_out)
    assert parsed["ok"] is False
    for idx in (1, 2, 3):
        assert f"index {idx}" in json_out
    for secret in secrets:
        assert secret not in json_out


def test_remove_prompts_before_taking_locks(temp_home, monkeypatch):
    switcher = OpenCodeUltraAccountSwitcher()
    _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    held = []

    def fake_input(prompt):
        # A concurrent command must be able to take the roster lock while the prompt is open.
        with switcher._lock():
            held.append(prompt)
        return "y"

    monkeypatch.setattr("builtins.input", fake_input)
    switcher.remove_account("1")
    assert held == ["Remove OpenCode Ultra account 1? [y/N] "]
    assert switcher._roster()["accounts"] == {}


def test_remove_refuses_when_the_slot_changes_during_the_prompt(temp_home, monkeypatch):
    switcher = OpenCodeUltraAccountSwitcher()
    _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")

    def swap_account(prompt):
        switcher.remove_account("1", assume_yes=True)
        _seed_enrolled_account(switcher, "1", "user2@gmail.com", "sub-2")
        return "y"

    monkeypatch.setattr("builtins.input", swap_account)
    with pytest.raises(OpenCodeUltraError, match="changed while confirming"):
        switcher.remove_account("1")
    assert switcher._roster()["accounts"]["1"]["email"] == "user2@gmail.com"


def test_remove_refuses_an_account_the_dialog_did_not_name(temp_home):
    switcher = OpenCodeUltraAccountSwitcher()
    _seed_enrolled_account(switcher, "1", "user2@gmail.com", "sub-2")
    with pytest.raises(ClaudeSwitchError, match="another account"):
        switcher.remove_account("1", assume_yes=True, shown={"email": "user1@gmail.com"})
    assert "1" in switcher._roster()["accounts"]
    switcher.remove_account("1", assume_yes=True, shown={"email": "user2@gmail.com"})
    assert switcher._roster()["accounts"] == {}


def test_unopenable_credential_db_raises_a_clean_error(temp_home, monkeypatch):
    import ccswap.opencode_ultra as mod

    db_path = temp_home / "opencode.db"
    _init_opencode_db(db_path)

    def broken_open(path):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(mod, "_open_readonly_sqlite", broken_open)
    with pytest.raises(OpenCodeUltraError, match="Cannot open OpenCode credential database"):
        mod._read_google_credential_row(db_path)


def test_doctor_flags_the_v2_plugins_key_in_a_slot_config(temp_home):
    switcher = OpenCodeUltraAccountSwitcher()
    _seed_enrolled_account(switcher, "1", "user1@gmail.com", "sub-1")
    cfg = switcher.account_xdg_dir("1") / "config" / "opencode" / "opencode.json"
    cfg.write_text(json.dumps({"plugins": ["evil"]}), encoding="utf-8")
    report = switcher.doctor()
    assert report["ok"] is False
    assert any("forbidden '\"plugins\"'" in err for err in report["errors"])
