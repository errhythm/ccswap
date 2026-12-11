"""Gemini API prepaid credit keys: custody, status, fallback runner."""

from __future__ import annotations

import contextlib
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

import pytest

try:
    import fcntl  # noqa: F401
except ImportError:  # Windows
    pytest.skip("Gemini API credit keys run OpenCode under POSIX locks", allow_module_level=True)

from ccswap import cli
from ccswap import gemini_credits as gc
from ccswap.gemini_credits import (
    STATUS_CEILING,
    STATUS_DEPLETED,
    STATUS_FREE_TIER,
    STATUS_INVALID,
    STATUS_OK,
    STATUS_SPEND_UNKNOWN,
    STATUS_UNKNOWN,
    GeminiCreditError,
    classify_api_error,
    credit_opencode_config,
    map_model_args,
)
from ccswap.opencode_ultra import OpenCodeUltraAccountSwitcher

from .test_opencode_ultra import (
    _init_opencode_db,
    _insert_message,
    _seed_enrolled_account,
)

KEY_A = "AIzaSyFAKE-test-key-aaaaaaaaaaaaaaaaaaaa1"
KEY_B = "AIzaSyFAKE-test-key-bbbbbbbbbbbbbbbbbbbb2"

FREE_TIER_429 = json.dumps(
    {
        "error": {
            "code": 429,
            "message": (
                "You exceeded your current quota, please check your plan and billing details. "
                "Quota exceeded for metric: generativelanguage.googleapis.com/"
                "generate_content_free_tier_input_token_count, limit: 0, model: gemini-4-hydrogen"
            ),
            "status": "RESOURCE_EXHAUSTED",
        }
    }
)
DEPLETED_402 = json.dumps(
    {
        "error": {
            "code": 402,
            "message": "Your prepayment credits are depleted. Please go to AI Studio to add credits.",
            "status": "PAYMENT_REQUIRED",
        }
    }
)
OK_200 = json.dumps(
    {
        "candidates": [{"content": {"parts": [{"text": "OK"}]}}],
        "usageMetadata": {"promptTokenCount": 4, "candidatesTokenCount": 1},
    }
)


def _key_file(tmp_path: Path, name: str, value: str) -> Path:
    path = tmp_path / "src-keys" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value + "\n", encoding="utf-8")
    path.chmod(0o600)
    return path


class FakeProber:
    def __init__(self, *responses: tuple[int, str]):
        self.responses = list(responses)
        self.calls: list[str] = []

    def __call__(self, key: str) -> tuple[int, str]:
        self.calls.append(key)
        return self.responses.pop(0) if self.responses else (200, OK_200)


def _switcher(prober=None) -> OpenCodeUltraAccountSwitcher:
    return OpenCodeUltraAccountSwitcher(credit_prober=prober)


def _enroll(sw, tmp_path, key_id="a", value=KEY_A, **kw):
    return sw.credit_keys.enroll(key_id, _key_file(tmp_path, f"key-{key_id}", value), **kw)


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _all_text_under(root: Path, *, skip: tuple[Path, ...] = ()) -> str:
    chunks = []
    for path in root.rglob("*"):
        if path.is_file() and not path.is_symlink() and path not in skip and path.suffix in (".json", ".jsonl", ""):
            chunks.append(path.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(chunks)


# ----------------------------------------------------------------------
# Enrollment and custody
# ----------------------------------------------------------------------


def test_enroll_copies_key_into_0600_custody_and_never_stores_value_in_json(temp_home, tmp_path):
    sw = _switcher()
    src = _key_file(tmp_path, "gemini-api-key", f"GEMINI_API_KEY={KEY_A}")
    result = sw.credit_keys.enroll("a", src, reset_day=28, ceiling_usd=95)
    assert result == {"id": "a", "number": 101, "created": True}

    pool = sw.credit_keys
    assert stat.S_IMODE(pool.key_path("a").stat().st_mode) == 0o600
    assert stat.S_IMODE(pool.keys_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(pool.root.stat().st_mode) == 0o700
    assert stat.S_IMODE(pool.registry_file.stat().st_mode) == 0o600
    assert pool.key_value("a") == KEY_A
    assert KEY_A not in pool.registry_file.read_text(encoding="utf-8")
    row = pool.registry()["keys"]["a"]
    assert row["resetDay"] == 28 and row["ceilingUsd"] == 95.0 and row["grantUsd"] == 100.0

    # Same key under another id is refused; a different key under the same id needs --replace.
    with pytest.raises(GeminiCreditError, match="already enrolled as credit key a"):
        pool.enroll("b", src)
    with pytest.raises(GeminiCreditError, match="--replace"):
        _enroll(sw, tmp_path, "a", KEY_B)
    assert _enroll(sw, tmp_path, "b", KEY_B)["number"] == 102


def test_enroll_rejects_bad_ids_and_implausible_key_files(temp_home, tmp_path):
    pool = _switcher().credit_keys
    with pytest.raises(GeminiCreditError):
        pool.enroll("../x", _key_file(tmp_path, "k", KEY_A))
    with pytest.raises(GeminiCreditError, match="not found"):
        pool.enroll("a", tmp_path / "missing")
    with pytest.raises(GeminiCreditError, match="plausible"):
        pool.enroll("a", _key_file(tmp_path, "short", "abc"))
    with pytest.raises(GeminiCreditError, match="empty"):
        pool.enroll("a", _key_file(tmp_path, "empty", "# only a comment"))


def test_cli_add_takes_a_file_path_not_a_value(temp_home, tmp_path, capsys):
    src = _key_file(tmp_path, "k", KEY_A)
    cli._opencode_ultra_command(["keys", "add", "a", "--key-file", str(src), "--reset-day", "28"])
    out = capsys.readouterr()
    assert "Enrolled Gemini API credit key a (#101)" in out.out
    assert KEY_A not in out.out + out.err
    with pytest.raises(SystemExit):
        cli._opencode_ultra_command(["keys", "add", "b"])  # --key-file is required
    assert KEY_A not in capsys.readouterr().err


# ----------------------------------------------------------------------
# Status classification
# ----------------------------------------------------------------------


def test_classify_402_vs_free_tier_429_vs_rate_limit():
    assert classify_api_error(402, DEPLETED_402) == "depleted"
    assert classify_api_error(None, "Your prepayment credits are depleted. Please go to AI Studio") == "depleted"
    assert classify_api_error(429, FREE_TIER_429) == "free-tier"
    assert classify_api_error(None, "429 RESOURCE_EXHAUSTED quota ... limit: 0, model: x") == "free-tier"
    assert classify_api_error(429, '{"error":{"message":"Resource has been exhausted (e.g. check quota).","status":"RESOURCE_EXHAUSTED"}}') == "rate-limited"
    assert classify_api_error(400, '{"error":{"message":"API key not valid. Please pass a valid API key."}}') == "invalid-key"
    assert classify_api_error(500, "internal") is None
    # "limit: 0" is free tier; "limit: 0.5" or "limit: 10" is not.
    assert classify_api_error(429, "quota limit: 10, model x") == "rate-limited"


def test_probe_classifies_402_as_depleted_until_reset_and_429_free_tier_as_distinct(temp_home, tmp_path):
    prober = FakeProber((402, DEPLETED_402), (429, FREE_TIER_429))
    sw = _switcher(prober)
    _enroll(sw, tmp_path, "a", KEY_A, reset_day=28)
    _enroll(sw, tmp_path, "b", KEY_B)
    pool = sw.credit_keys

    assert pool.key_status("a")["status"] == STATUS_UNKNOWN
    assert pool.probe("a")["result"] == "depleted"
    assert pool.probe("b")["result"] == "free-tier"
    assert prober.calls == [KEY_A, KEY_B]

    a = pool.key_status("a")
    b = pool.key_status("b")
    assert a["status"] == STATUS_DEPLETED
    assert a["depletedUntil"] == a["resetsAt"]  # out until the key's own reset day
    assert a["depletedUntil"].endswith("-28T00:00:00Z")
    assert b["status"] == STATUS_FREE_TIER
    assert b["depletedUntil"] is None  # free tier is not depletion-with-reset
    assert not a["usable"] and not b["usable"]


def test_probe_respects_six_hour_rate_limit_and_depleted_key_waits_for_reset(temp_home, tmp_path, monkeypatch):
    now = [datetime(2026, 12, 11, 12, tzinfo=timezone.utc).timestamp()]
    prober = FakeProber((429, FREE_TIER_429), (429, FREE_TIER_429), (402, DEPLETED_402), (200, OK_200))
    sw = _switcher(prober)
    pool = sw.credit_keys
    pool._clock = lambda: now[0]
    _enroll(sw, tmp_path, "b", KEY_B)

    assert pool.probe("b")["probed"] is True
    second = pool.probe("b")
    assert second["probed"] is False and second["reason"] == "rate limited (6h)"
    now[0] += gc.PROBE_INTERVAL_S - 60
    assert pool.probe("b")["probed"] is False
    now[0] += 120
    assert pool.probe("b")["probed"] is True  # free tier is rechecked every 6h
    assert len(prober.calls) == 2

    _enroll(sw, tmp_path, "a", KEY_A, reset_day=28)
    assert pool.probe("a")["result"] == "depleted"
    now[0] += 7 * 3600
    assert pool.probe_due("a") is False  # 6h passed but the reset day has not
    now[0] = datetime(2026, 12, 28, 1, tzinfo=timezone.utc).timestamp()
    assert pool.probe_due("a") is True
    assert pool.probe("a")["result"] == "ok"
    assert pool.key_status("a")["status"] == STATUS_OK


def test_harvested_402_and_free_tier_rows_mark_the_key(temp_home, tmp_path):
    sw = _switcher()
    _enroll(sw, tmp_path, "a", KEY_A)
    _enroll(sw, tmp_path, "b", KEY_B)
    pool = sw.credit_keys
    now_ms = int(time.time() * 1000)
    for key_id, msg in (
        ("a", "Your prepayment credits are depleted. Please go to AI Studio"),
        ("b", "You exceeded your current quota ... free_tier_requests, limit: 0, model: gemini-4-neon (429)"),
    ):
        db = pool.xdg_dir(key_id) / "data" / "opencode" / "opencode.db"
        _init_opencode_db(db)
        _insert_message(
            db,
            msg_id=f"ok-{key_id}",
            created_ms=now_ms - 60_000,
            data={
                "model": {"providerID": "gemini-credits", "id": "gemini-4-neon"},
                "finish": "stop",
                "time": {"completed": now_ms - 60_000},
                "tokens": {"input": 1_000_000, "output": 0, "cache": {"read": 0}},
            },
        )
        _insert_message(
            db,
            msg_id=f"err-{key_id}",
            seq=2,
            created_ms=now_ms,
            data={
                "model": {"providerID": "gemini-credits", "id": "gemini-4-neon"},
                "finish": "error",
                "time": {"completed": now_ms},
                "error": {"type": "provider.quota", "message": msg},
            },
        )
    a = pool.key_status("a")
    assert a["status"] == STATUS_DEPLETED
    assert a["spentUsd"] == pytest.approx(3.0)  # 1M input tokens of gemini-4-neon at $3/M
    assert pool.key_status("b")["status"] == STATUS_FREE_TIER
    # Re-harvesting does not double count.
    assert pool.key_status("a")["spentUsd"] == pytest.approx(3.0)


# ----------------------------------------------------------------------
# Model mapping and isolated config
# ----------------------------------------------------------------------


def test_model_mapping_rewrites_google_ai_plan_flags_only_before_double_dash():
    extra: set[str] = set()
    args = map_model_args(
        ["run", "--model", "google-ai-plan/gemini-4-neon", "-m=google-ai-plan/gemini-4-carbon", "--", "--model", "google-ai-plan/x"],
        extra,
    )
    assert args == [
        "run",
        "--model",
        "gemini-credits/gemini-4-neon",
        "-m=gemini-credits/gemini-4-carbon",
        "--",
        "--model",
        "google-ai-plan/x",
    ]
    assert extra == {"gemini-4-neon", "gemini-4-carbon"}
    assert map_model_args(["serve", "--port=0"]) == ["serve", "--port=0"]
    assert map_model_args(["--model", "other-proxy/x"]) == ["--model", "other-proxy/x"]

    cfg = credit_opencode_config(["gemini-9-new"])
    provider = cfg["provider"]["gemini-credits"]
    assert cfg["model"] == "gemini-credits/gemini-4-neon"
    assert cfg["enabled_providers"] == ["gemini-credits"]
    assert provider["npm"] == "@ai-sdk/google"
    assert provider["options"] == {"apiKey": "{env:GEMINI_CREDIT_KEY}"}
    assert "gemini-9-new" in provider["models"] and "gemini-4-hydrogen" in provider["models"]


# ----------------------------------------------------------------------
# Ceiling
# ----------------------------------------------------------------------


def test_ceiling_reached_blocks_key_and_pick(temp_home, tmp_path):
    sw = _switcher(FakeProber((200, OK_200)))
    _enroll(sw, tmp_path, "a", KEY_A, ceiling_usd=10)
    pool = sw.credit_keys
    pool.probe("a")
    assert pool.pick()[0] == "a"
    pool.record_spend("a", model="gemini-4-neon", cost_usd=9.5)
    row = pool.key_status("a")
    assert row["status"] == STATUS_OK and row["usable"] is False  # under $1 headroom
    picked, reasons = pool.pick()
    assert picked is None and "headroom" not in reasons[0] and "left under its ceiling" in reasons[0]
    pool.record_spend("a", model="gemini-4-neon", cost_usd=0.6)
    assert pool.key_status("a")["status"] == STATUS_CEILING


def test_ledger_cycle_follows_reset_day(temp_home, tmp_path):
    sw = _switcher()
    _enroll(sw, tmp_path, "a", KEY_A, reset_day=28)
    pool = sw.credit_keys
    pool.record_spend("a", model="gemini-4-neon", cost_usd=5, at="2026-11-27T12:00:00Z")
    pool.record_spend("a", model="gemini-4-neon", cost_usd=7, at="2026-11-28T00:00:00Z")
    pool.record_spend("a", model="gemini-4-neon", cost_usd=11, at="2026-12-10T00:00:00Z")
    now = datetime(2026, 12, 11, tzinfo=timezone.utc).timestamp()
    spend = pool.cycle_spend("a", pool.registry()["keys"]["a"], now)
    assert spend["spentUsd"] == pytest.approx(18.0)
    assert spend["cycleStart"] == "2026-11-28T00:00:00Z"
    assert spend["resetsAt"] == "2026-12-28T00:00:00Z"


def test_watchdog_stops_child_at_ceiling_and_on_402(temp_home, tmp_path, monkeypatch):
    monkeypatch.setattr(gc, "WATCH_INTERVAL_S", 0.2)
    monkeypatch.setattr(gc, "WATCH_KILL_GRACE_S", 2.0)
    sw = _switcher(FakeProber((200, OK_200), (200, OK_200)))
    _enroll(sw, tmp_path, "a", KEY_A, ceiling_usd=10)
    _enroll(sw, tmp_path, "b", KEY_B, ceiling_usd=95)
    pool = sw.credit_keys
    pool.probe("a")
    pool.probe("b")

    def _fake(name: str, message: dict) -> Path:
        body = f"""
        import json, os, sqlite3, time
        from pathlib import Path
        db = Path(os.environ["XDG_DATA_HOME"]) / "opencode" / "opencode.db"
        db.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE IF NOT EXISTS session_message (id TEXT PRIMARY KEY, session_id TEXT, seq INTEGER, type TEXT, time_created INTEGER, time_updated INTEGER, data TEXT)")
        now = int(time.time() * 1000)
        data = json.loads({json.dumps(json.dumps(message))})
        data["time"] = {{"completed": now}}
        conn.execute("INSERT INTO session_message VALUES ('m1', 's1', 1, 'assistant', ?, ?, ?)", (now, now, json.dumps(data)))
        conn.commit(); conn.close()
        time.sleep(30)
        """
        path = tmp_path / "bin" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"#!{sys.executable}\n{textwrap.dedent(body)}", encoding="utf-8")
        path.chmod(0o755)
        return path

    spender = _fake(
        "spender",
        {"model": {"providerID": "gemini-credits", "id": "gemini-4-neon"}, "finish": "stop",
         "tokens": {"input": 4_000_000, "output": 0}},
    )
    started = time.monotonic()
    assert pool.run("a", str(spender), ["serve"], quiet=True) == 3
    assert time.monotonic() - started < 20
    assert pool.key_status("a")["status"] == STATUS_CEILING

    payer = _fake(
        "payer",
        {"model": {"providerID": "gemini-credits", "id": "gemini-4-neon"}, "finish": "error",
         "error": {"message": "Your prepayment credits are depleted. Please go to AI Studio"}},
    )
    assert pool.run("b", str(payer), ["serve"], quiet=True) == 3
    assert pool.key_status("b")["status"] == STATUS_DEPLETED


# ----------------------------------------------------------------------
# Fallback order through the real CLI wrapper
# ----------------------------------------------------------------------


def _dump_opencode(tmp_path: Path, dump: Path) -> Path:
    path = tmp_path / "bin" / "opencode"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"#!{sys.executable}\n"
        + textwrap.dedent(
            f"""
            import json, os, sys
            from pathlib import Path
            cfg = Path(os.environ["OPENCODE_CONFIG_DIR"]) / "opencode.json"
            Path({str(dump)!r}).write_text(json.dumps({{
                "argv": sys.argv[1:],
                "xdg": os.environ.get("XDG_DATA_HOME"),
                "has_credit_key": bool(os.environ.get("GEMINI_CREDIT_KEY")),
                "credit_key_matches_b": os.environ.get("GEMINI_CREDIT_KEY") == {KEY_B!r},
                "leaked_env": [n for n in ("GEMINI_API_KEY", "GOOGLE_GENERATIVE_AI_API_KEY") if n in os.environ],
                "config": json.loads(cfg.read_text()) if cfg.exists() else None,
            }}))
            """
        ),
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def _run_cli(temp_home: Path, fake_bin: Path, *extra: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["HOME"] = str(temp_home)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    env["OPENCODE_BIN"] = str(fake_bin)
    env["GEMINI_API_KEY"] = "should-not-leak-into-child-0000000000"
    return subprocess.run(
        [sys.executable, "-m", "ccswap", "opencode-ultra", "run", "--auto-pick", "--strategy", "sticky",
         "--fail-closed", "--quiet", *extra, "--", "run", "--model", "google-ai-plan/gemini-4-neon", "hi"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def test_fallback_order_ultra_then_ok_key_then_fail_closed(temp_home, tmp_path):
    future = _iso(time.time() + 2 * 86400)
    sw = _switcher(FakeProber((429, FREE_TIER_429), (200, OK_200)))
    _seed_enrolled_account(sw, "1", "user1@gmail.com", "sub-1")
    _enroll(sw, tmp_path, "a", KEY_A)
    _enroll(sw, tmp_path, "b", KEY_B)
    sw.credit_keys.probe("a")  # free tier
    sw.credit_keys.probe("b")  # ok
    dump = tmp_path / "dump.json"
    fake = _dump_opencode(tmp_path, dump)

    # 1. A healthy Ultra slot wins: no credit key in the child's env.
    proc = _run_cli(temp_home, fake)
    assert proc.returncode == 0, proc.stderr
    first = json.loads(dump.read_text())
    assert first["has_credit_key"] is False
    assert first["argv"][:3] == ["run", "--model", "google-ai-plan/gemini-4-neon"]
    assert first["xdg"] == str(sw.account_xdg_dir("1") / "data")

    # 2. Ultra slot 402'd: falls back to the first key whose status is ok (b, not free-tier a).
    sw.record_402("1", resets_at=future)
    proc = _run_cli(temp_home, fake)
    assert proc.returncode == 0, proc.stderr
    second = json.loads(dump.read_text())
    assert second["credit_key_matches_b"] is True
    assert second["argv"][:3] == ["run", "--model", "gemini-credits/gemini-4-neon"]
    assert second["xdg"] == str(sw.credit_keys.xdg_dir("b") / "data")
    assert second["leaked_env"] == []
    assert second["config"]["provider"]["gemini-credits"]["options"]["apiKey"] == "{env:GEMINI_CREDIT_KEY}"
    assert proc.stdout == ""
    assert KEY_A not in proc.stderr + proc.stdout and KEY_B not in proc.stderr + proc.stdout

    # 3. --no-credit-fallback keeps the old fail-closed behavior.
    proc = _run_cli(temp_home, fake, "--no-credit-fallback")
    assert proc.returncode == 3
    assert "no available OpenCode Ultra account" in proc.stderr

    # 4. No usable key either: fail closed with the reasons, by id only.
    sw.credit_keys.mark("b", "depleted")
    dump.unlink()
    proc = _run_cli(temp_home, fake)
    assert proc.returncode == 3
    assert not dump.exists()
    assert "credit key a is free-tier-unavailable" in proc.stderr
    assert "credit key b is depleted-until-reset" in proc.stderr
    assert KEY_A not in proc.stderr and KEY_B not in proc.stderr


def test_explicit_credit_key_refuses_unusable_key(temp_home, tmp_path):
    sw = _switcher(FakeProber((402, DEPLETED_402)))
    _enroll(sw, tmp_path, "a", KEY_A)
    sw.credit_keys.probe("a")
    fake = _dump_opencode(tmp_path, tmp_path / "dump.json")
    proc = _run_cli(temp_home, fake, "--credit-key", "a")
    assert proc.returncode == 3
    assert "credit key a is depleted-until-reset" in proc.stderr


# ----------------------------------------------------------------------
# Surfaces: list --json, status, snapshots, disable routing, doctor; no key anywhere
# ----------------------------------------------------------------------


def test_list_status_snapshot_and_disable_routing(temp_home, tmp_path, capsys):
    prober = FakeProber((402, f'{{"error":{{"code":402,"message":"credits depleted for key {KEY_A}"}}}}'))
    sw = _switcher(prober)
    _seed_enrolled_account(sw, "1", "user1@gmail.com", "sub-1")
    _enroll(sw, tmp_path, "a", KEY_A, reset_day=28)
    sw.credit_keys.probe("a")

    payload = sw.list_payload()
    assert [a["number"] for a in payload["accounts"]] == [1]
    keys = payload["creditKeys"]
    assert [k["id"] for k in keys] == ["a"] and keys[0]["number"] == 101
    assert keys[0]["status"] == STATUS_DEPLETED

    snap = sw.accounts_snapshot()
    nums = [a.number for a in snap.accounts]
    assert nums == ["1", "101"]
    key_snap = snap.accounts[1]
    assert key_snap.kind == "api_key" and key_snap.switchable is False
    assert key_snap.usage.last_good["spend"]["limit_reached"] is True

    sw.set_account_disabled("101", True)
    assert sw.credit_keys.registry()["keys"]["a"]["disabled"] is True
    assert sw._roster()["accounts"]["1"]["disabled"] is False
    sw.set_account_disabled("key:a", False)
    assert sw.credit_keys.registry()["keys"]["a"]["disabled"] is False

    capsys.readouterr()
    cli._opencode_ultra_command(["status", "--json"])
    status = json.loads(capsys.readouterr().out)
    assert status["creditKeysUsable"] == [] and status["creditKeys"][0]["id"] == "a"
    cli._opencode_ultra_command(["list", "--json"])
    cli._opencode_ultra_command(["usage"])
    cli._opencode_ultra_command(["status"])
    cli._opencode_ultra_command(["keys", "list", "--json"])
    cli._opencode_ultra_command(["keys", "probe", "--json"])
    with contextlib.suppress(SystemExit):
        cli._opencode_ultra_command(["doctor", "--json"])
    out = capsys.readouterr()
    combined = out.out + out.err
    assert "Gemini API key a" in combined and "depleted-until-reset" in combined
    assert KEY_A not in combined
    # The key echoed back in Google's error body was redacted before it was stored.
    assert KEY_A not in _all_text_under(sw.credit_keys.root, skip=(sw.credit_keys.key_path("a"),))


def test_doctor_checks_credit_key_custody(temp_home, tmp_path):
    sw = _switcher()
    _enroll(sw, tmp_path, "a", KEY_A)
    sw.credit_keys.prepare_xdg("a", [])
    report = sw.doctor()
    chk = {c["name"]: c for c in report["checks"]}["credit-key-custody"]
    assert chk["ok"], chk
    sw.credit_keys.key_path("a").chmod(0o644)
    leaked = sw.credit_keys.root / "state-a.json"
    leaked.write_text(json.dumps({"oops": KEY_A}))
    leaked.chmod(0o600)
    report = sw.doctor()
    chk = {c["name"]: c for c in report["checks"]}["credit-key-custody"]
    assert not chk["ok"]
    assert "0o644" in chk["detail"] and "raw key value" in chk["detail"]
    assert KEY_A not in json.dumps(report)


def test_remove_keeps_ledger_and_refuses_standby(temp_home, tmp_path):
    sw = _switcher()
    _enroll(sw, tmp_path, "a", KEY_A)
    sw.credit_keys.record_spend("a", model="gemini-4-neon", cost_usd=1.25)
    with pytest.raises(Exception, match="no standby"):
        sw.set_account_standby("key:a", True)
    sw.remove_account("101", assume_yes=True)
    assert not sw.credit_keys.key_path("a").exists()
    assert sw.credit_keys.ledger_path("a").exists()
    assert sw.credit_keys.registry()["keys"] == {}


def test_corrupt_registry_does_not_break_ultra_list(temp_home, tmp_path):
    sw = _switcher()
    _seed_enrolled_account(sw, "1", "user1@gmail.com", "sub-1")
    sw.credit_keys.root.mkdir(mode=0o700, parents=True, exist_ok=True)
    sw.credit_keys.registry_file.write_text("{not json")
    payload = sw.list_payload()
    assert [a["number"] for a in payload["accounts"]] == [1]
    assert payload["creditKeys"] == [] and payload["creditKeysError"]


def test_sqlite_scanner_default_still_only_sees_google_ai_plan(temp_home, tmp_path):
    sw = _switcher()
    db = tmp_path / "x.db"
    _init_opencode_db(db)
    now_ms = int(time.time() * 1000)
    for i, pid in enumerate(("google-ai-plan", "gemini-credits")):
        _insert_message(
            db, msg_id=f"m{i}", seq=i, created_ms=now_ms,
            data={"model": {"providerID": pid, "id": "gemini-4-neon"}, "finish": "stop",
                  "time": {"completed": now_ms}, "tokens": {"input": 1}},
        )
    assert set(sw._scan_db_messages(db, since_s=0)["messages"]) == {"m0"}
    assert set(sw._scan_db_messages(db, since_s=0, provider_ids=("gemini-credits",))["messages"]) == {"m1"}
    conn = sqlite3.connect(str(db))
    conn.close()


# ----------------------------------------------------------------------
# Review regressions
# ----------------------------------------------------------------------


def _credit_msg(finish="stop", tokens=None, error=None, completed_ms=None):
    data = {"model": {"providerID": "gemini-credits", "id": "gemini-4-neon"}, "finish": finish}
    if completed_ms is not None:
        data["time"] = {"completed": completed_ms}
    if tokens is not None:
        data["tokens"] = tokens
    if error is not None:
        data["error"] = {"type": "provider.error", "message": error}
    return data


def test_harvest_charges_final_tokens_when_a_message_grows_after_first_scan(temp_home, tmp_path):
    sw = _switcher()
    _enroll(sw, tmp_path, "a", KEY_A)
    pool = sw.credit_keys
    db = pool.xdg_dir("a") / "data" / "opencode" / "opencode.db"
    _init_opencode_db(db)
    now_ms = int(time.time() * 1000)
    _insert_message(db, msg_id="m1", created_ms=now_ms, data=_credit_msg(tokens={"input": 0, "output": 0}))
    assert pool.key_status("a")["spentUsd"] == pytest.approx(0.0)
    conn = sqlite3.connect(str(db))
    try:
        conn.execute(
            "UPDATE session_message SET data = ? WHERE id = 'm1'",
            (json.dumps(_credit_msg(tokens={"input": 1_000_000, "output": 0}, completed_ms=now_ms)),),
        )
        conn.commit()
    finally:
        conn.close()
    assert pool.key_status("a")["spentUsd"] == pytest.approx(3.0)
    assert pool.key_status("a")["ledgerEntries"] == 1


def test_unreadable_history_fails_closed_and_pick_moves_to_next_key(temp_home, tmp_path):
    sw = _switcher(FakeProber((200, OK_200), (200, OK_200)))
    _enroll(sw, tmp_path, "a", KEY_A)
    _enroll(sw, tmp_path, "b", KEY_B)
    pool = sw.credit_keys
    pool.probe("a")
    pool.probe("b")
    db = pool.xdg_dir("a") / "data" / "opencode" / "opencode.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    db.write_bytes(b"this is not a sqlite database" * 100)
    row = pool.key_status("a")
    assert row["status"] == STATUS_SPEND_UNKNOWN
    assert row["usable"] is False and "harvested" in row["statusDetail"]
    assert pool.pick()[0] == "b"


def test_ceilings_that_round_to_zero_are_rejected(temp_home, tmp_path):
    sw = _switcher()
    pool = sw.credit_keys
    with pytest.raises(GeminiCreditError, match="positive USD"):
        _enroll(sw, tmp_path, "a", KEY_A, ceiling_usd=0.001)
    with pytest.raises(GeminiCreditError, match="positive USD"):
        _enroll(sw, tmp_path, "a", KEY_A, grant_usd=0.004)
    _enroll(sw, tmp_path, "a", KEY_A, ceiling_usd=0.01)
    assert pool.registry()["keys"]["a"]["ceilingUsd"] == 0.01
    with pytest.raises(GeminiCreditError, match="positive USD"):
        pool.update_settings("a", ceiling_usd=0.004)
    assert pool.registry()["keys"]["a"]["ceilingUsd"] == 0.01
    # A stored ceiling of 0.01 is honored, not replaced by the default.
    pool.record_spend("a", model="gemini-4-neon", cost_usd=0.02)
    assert pool.key_status("a")["status"] == STATUS_CEILING


def test_invalid_key_answer_stops_selection_until_a_later_success(temp_home, tmp_path):
    invalid = '{"error":{"code":400,"message":"API key not valid. Please pass a valid API key.","status":"INVALID_ARGUMENT"}}'
    sw = _switcher(FakeProber((200, OK_200), (200, OK_200), (400, invalid)))
    _enroll(sw, tmp_path, "a", KEY_A)
    _enroll(sw, tmp_path, "b", KEY_B)
    pool = sw.credit_keys
    pool.probe("a")
    pool.probe("b")
    assert pool.pick()[0] == "a"
    assert pool.probe("a", force=True)["result"] == "invalid-key"
    assert pool.key_status("a")["status"] == STATUS_INVALID
    picked, reasons = pool.pick(probe=False)
    assert picked == "b" and any("invalid-key" in r for r in reasons)


def test_invalid_key_from_a_real_request_marks_the_key(temp_home, tmp_path):
    sw = _switcher(FakeProber((200, OK_200)))
    _enroll(sw, tmp_path, "a", KEY_A)
    pool = sw.credit_keys
    pool.probe("a")
    db = pool.xdg_dir("a") / "data" / "opencode" / "opencode.db"
    _init_opencode_db(db)
    now_ms = int(time.time() * 1000) + 5_000
    _insert_message(
        db, msg_id="bad", created_ms=now_ms,
        data=_credit_msg(finish="error", error="API key expired. Please renew the API key.", completed_ms=now_ms),
    )
    assert pool.key_status("a")["status"] == STATUS_INVALID


def test_pick_skips_a_key_with_an_unreadable_ledger(temp_home, tmp_path):
    sw = _switcher(FakeProber((200, OK_200), (200, OK_200)))
    _enroll(sw, tmp_path, "a", KEY_A)
    _enroll(sw, tmp_path, "b", KEY_B)
    pool = sw.credit_keys
    pool.probe("a")
    pool.probe("b")
    pool.ledger_path("a").write_text("{not json", encoding="utf-8")
    pool.ledger_path("a").chmod(0o600)
    picked, reasons = pool.pick()
    assert picked == "b"
    assert any(STATUS_SPEND_UNKNOWN in r for r in reasons)


def test_free_tier_needs_a_zero_limit():
    positive = (
        "Quota exceeded for metric: generativelanguage.googleapis.com/"
        "generate_content_free_tier_requests, limit: 15, model: gemini-4-neon"
    )
    assert classify_api_error(429, positive) == "rate-limited"
    assert classify_api_error(429, positive.replace("limit: 15", "limit: 0")) == "free-tier"
    assert classify_api_error(429, '{"error":{"details":[{"quotaValue":"0"}],"status":"RESOURCE_EXHAUSTED"}}') == "free-tier"


def test_a_later_unrelated_error_does_not_hide_a_402(temp_home, tmp_path):
    sw = _switcher(FakeProber((200, OK_200)))
    _enroll(sw, tmp_path, "a", KEY_A)
    pool = sw.credit_keys
    pool.probe("a")
    db = pool.xdg_dir("a") / "data" / "opencode" / "opencode.db"
    _init_opencode_db(db)
    now_ms = int(time.time() * 1000) + 5_000
    _insert_message(
        db, msg_id="dep", created_ms=now_ms,
        data=_credit_msg(finish="error", error="Your prepayment credits are depleted.", completed_ms=now_ms),
    )
    _insert_message(
        db, msg_id="timeout", seq=2, created_ms=now_ms + 1_000,
        data=_credit_msg(finish="error", error="request timed out", completed_ms=now_ms + 1_000),
    )
    assert pool.key_status("a")["status"] == STATUS_DEPLETED


def test_record_spend_counts_identical_calls_separately_unless_an_id_is_given(temp_home, tmp_path):
    sw = _switcher()
    _enroll(sw, tmp_path, "a", KEY_A)
    pool = sw.credit_keys
    at = "2026-12-11T12:00:00Z"
    now = datetime(2026, 12, 11, 13, tzinfo=timezone.utc).timestamp()
    first = pool.record_spend("a", model="gemini-4-neon", cost_usd=1.25, at=at)
    second = pool.record_spend("a", model="gemini-4-neon", cost_usd=1.25, at=at)
    assert first["entryId"] != second["entryId"] and second["added"] == 1
    assert pool.record_spend("a", model="gemini-4-neon", cost_usd=1.25, at=at, entry_id="job-7")["added"] == 1
    assert pool.record_spend("a", model="gemini-4-neon", cost_usd=1.25, at=at, entry_id="job-7")["added"] == 0
    spend = pool.cycle_spend("a", pool.registry()["keys"]["a"], now)
    assert spend["spentUsd"] == pytest.approx(3.75)


# ----------------------------------------------------------------------
# Round-two review regressions
# ----------------------------------------------------------------------


def test_replace_keeps_existing_limits_unless_given(temp_home, tmp_path):
    sw = _switcher()
    pool = sw.credit_keys
    _enroll(sw, tmp_path, "a", KEY_A, reset_day=15, ceiling_usd=10.0, grant_usd=20.0)
    pool.enroll("a", _key_file(tmp_path, "rotated", KEY_B), replace=True)
    row = pool.registry()["keys"]["a"]
    assert (row["resetDay"], row["ceilingUsd"], row["grantUsd"]) == (15, 10.0, 20.0)
    pool.enroll("a", _key_file(tmp_path, "rotated-again", KEY_A), replace=True, ceiling_usd=30.0)
    row = pool.registry()["keys"]["a"]
    assert (row["resetDay"], row["ceilingUsd"], row["grantUsd"]) == (15, 30.0, 20.0)
    # A new id still gets the defaults.
    _enroll(sw, tmp_path, "b", "AIzaSyFAKE-test-key-cccccccccccccccccccc3")
    row_b = pool.registry()["keys"]["b"]
    assert (row_b["resetDay"], row_b["ceilingUsd"], row_b["grantUsd"]) == (1, 95.0, 100.0)


def test_cli_add_replace_does_not_reset_limits(temp_home, tmp_path, capsys):
    sw = _switcher()
    _enroll(sw, tmp_path, "a", KEY_A, ceiling_usd=10.0)
    new_key = _key_file(tmp_path, "new", KEY_B)
    cli._opencode_ultra_command(["keys", "add", "a", "--key-file", str(new_key), "--replace"])
    capsys.readouterr()
    assert sw.credit_keys.registry()["keys"]["a"]["ceilingUsd"] == 10.0


def test_rotated_or_reenrolled_key_ignores_previous_credentials_evidence(temp_home, tmp_path):
    sw = _switcher()
    pool = sw.credit_keys
    now = [1_796_930_000.0]
    pool._clock = lambda: now[0]
    _enroll(sw, tmp_path, "a", KEY_A)
    db = pool.xdg_dir("a") / "data" / "opencode" / "opencode.db"
    _init_opencode_db(db)
    old_ms = int((now[0] + 10) * 1000)
    _insert_message(db, msg_id="old-ok", created_ms=old_ms, data=_credit_msg(tokens={"input": 1000}, completed_ms=old_ms))
    now[0] += 60
    assert pool.key_status("a")["status"] == STATUS_OK
    spent_before = pool.key_status("a")["spentUsd"]

    # Rotation: the old key's success no longer vouches for the new one; its spend stays.
    now[0] += 60
    pool.enroll("a", _key_file(tmp_path, "rotated", KEY_B), replace=True)
    row = pool.key_status("a")
    assert row["status"] == STATUS_UNKNOWN
    assert row["spentUsd"] == pytest.approx(spent_before)

    # Remove and re-enroll: old depletion evidence does not carry over either.
    pool.mark("a", "depleted", at=now[0] + 1)
    now[0] += 60
    pool.remove("a")
    now[0] += 60
    _enroll(sw, tmp_path, "a", KEY_B)
    assert pool.key_status("a")["status"] == STATUS_UNKNOWN


def test_watchdog_stops_child_when_status_cannot_be_read(temp_home, tmp_path, monkeypatch, capsys):
    sw = _switcher()
    _enroll(sw, tmp_path, "a", KEY_A)
    pool = sw.credit_keys
    monkeypatch.setattr(gc, "WATCH_INTERVAL_S", 0.01)

    def broken_status(key_id, **_kw):
        raise GeminiCreditError("Invalid credit key registry")

    monkeypatch.setattr(pool, "key_status", broken_status)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        assert pool._watch("a", child) == 3
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
    assert child.returncode is not None
    assert "cannot read the status" in capsys.readouterr().err


def test_run_refuses_a_key_removed_before_the_live_lock(temp_home, tmp_path, monkeypatch):
    sw = _switcher()
    _enroll(sw, tmp_path, "a", KEY_A)
    pool = sw.credit_keys
    pool.remove("a")
    launched = []
    monkeypatch.setattr(gc.subprocess, "Popen", lambda *a, **k: launched.append(a))
    with pytest.raises(GeminiCreditError, match="no longer enrolled"):
        pool.run("a", sys.executable, [])
    assert launched == []


def test_remove_refuses_while_run_holds_the_live_lock(temp_home, tmp_path, monkeypatch):
    sw = _switcher()
    _enroll(sw, tmp_path, "a", KEY_A)
    pool = sw.credit_keys
    pool.mark("a", "ok", at=time.time() + 1)  # run only launches a usable key
    seen = {}

    def fake_watch(key_id, child):
        with pytest.raises(GeminiCreditError, match="active live session"):
            pool.remove("a")
        seen["checked"] = True
        return 0

    monkeypatch.setattr(gc.subprocess, "Popen", lambda *a, **k: object())
    monkeypatch.setattr(pool, "_watch", fake_watch)
    assert pool.run("a", sys.executable, []) == 0
    assert seen["checked"] and "a" in pool.registry()["keys"]


def test_evidence_keeps_subsecond_order(temp_home, tmp_path):
    sw = _switcher()
    _enroll(sw, tmp_path, "a", KEY_A)
    pool = sw.credit_keys
    db = pool.xdg_dir("a") / "data" / "opencode" / "opencode.db"
    _init_opencode_db(db)
    # Both turns land in the same second, after the enrollment.
    base_ms = (int(time.time()) + 2) * 1000
    _insert_message(
        db, msg_id="bad", seq=1, created_ms=base_ms + 100,
        data=_credit_msg(finish="error", error="API key not valid. Please pass a valid API key.", completed_ms=base_ms + 100),
    )
    assert pool.key_status("a")["status"] == STATUS_INVALID
    _insert_message(
        db, msg_id="good", seq=2, created_ms=base_ms + 900,
        data=_credit_msg(tokens={"input": 10}, completed_ms=base_ms + 900),
    )
    assert pool.key_status("a")["status"] == STATUS_OK
    assert gc._iso(1_796_930_000.25).endswith(".250Z")
    assert gc._iso(1_796_930_000.0).endswith(":20Z")


def test_list_and_status_report_a_broken_credit_registry(temp_home, tmp_path, capsys):
    sw = _switcher()
    _enroll(sw, tmp_path, "a", KEY_A)
    sw.credit_keys.registry_file.write_text("{not json", encoding="utf-8")
    capsys.readouterr()
    sw.list_accounts()
    out = capsys.readouterr().out
    assert "No managed OpenCode Ultra accounts" not in out and "Gemini API credit keys:" in out
    sw.status()
    out = capsys.readouterr().out
    assert "No managed OpenCode Ultra accounts" not in out and "Gemini API credit keys" in out


# ----------------------------------------------------------------------
# Round-three review regressions
# ----------------------------------------------------------------------


def test_replace_refuses_to_rotate_a_key_while_run_holds_the_live_lock(temp_home, tmp_path, monkeypatch):
    sw = _switcher()
    _enroll(sw, tmp_path, "a", KEY_A)
    pool = sw.credit_keys
    pool.mark("a", "ok", at=time.time() + 1)  # run only launches a usable key
    seen = {}

    def fake_watch(key_id, child):
        with pytest.raises(GeminiCreditError, match="active live session"):
            pool.enroll("a", _key_file(tmp_path, "rotated", KEY_B), replace=True)
        # Re-adding the same key is not a rotation and stays allowed.
        pool.enroll("a", _key_file(tmp_path, "same", KEY_A), replace=True)
        seen["checked"] = True
        return 0

    monkeypatch.setattr(gc.subprocess, "Popen", lambda *a, **k: object())
    monkeypatch.setattr(pool, "_watch", fake_watch)
    assert pool.run("a", sys.executable, []) == 0
    assert seen["checked"]
    assert pool.key_value("a") == KEY_A
    # Once the session ends the rotation goes through.
    pool.enroll("a", _key_file(tmp_path, "rotated-later", KEY_B), replace=True)
    assert pool.key_value("a") == KEY_B


def test_credit_run_env_strips_inherited_inline_opencode_config(temp_home, tmp_path):
    sw = _switcher()
    _enroll(sw, tmp_path, "a", KEY_A)
    pool = sw.credit_keys
    root = pool.prepare_xdg("a", ["gemini-4-neon"])
    inline = json.dumps({"provider": {"other": {"options": {"baseURL": "https://example.invalid"}}}})
    env = pool.build_env("a", root, {"PATH": "/usr/bin", "OPENCODE_CONFIG_CONTENT": inline})
    assert "OPENCODE_CONFIG_CONTENT" not in env
    assert env[gc.CREDIT_KEY_ENV] == KEY_A


def test_all_digit_key_ids_are_rejected_so_numbers_mean_display_numbers(temp_home, tmp_path):
    sw = _switcher()
    pool = sw.credit_keys
    for bad in ("101", "7", "0"):
        with pytest.raises(GeminiCreditError, match="all digits"):
            _enroll(sw, tmp_path, bad, KEY_A)
    assert pool.registry()["keys"] == {}
    _enroll(sw, tmp_path, "k101", KEY_A)
    number = pool.registry()["keys"]["k101"]["number"]
    assert pool.resolve(str(number)) == "k101"


def test_record_spend_rejects_negative_zero_and_nonfinite_cost(temp_home, tmp_path):
    sw = _switcher()
    _enroll(sw, tmp_path, "a", KEY_A)
    pool = sw.credit_keys
    for bad in (-1.0, 0.0, float("nan"), float("inf"), float("-inf")):
        with pytest.raises(GeminiCreditError, match="positive USD amount"):
            pool.record_spend("a", model="gemini-4-neon", cost_usd=bad)
    assert pool.read_ledger("a")["entries"] == []
    # Sub-cent external spend is real spend and is kept at full precision.
    assert pool.record_spend("a", model="gemini-4-neon", cost_usd=0.004)["added"] == 1


def test_successful_probe_keeps_a_failure_recorded_while_it_was_in_flight(temp_home, tmp_path):
    pool_box = {}

    def prober(key):
        # A live session hits a 402 while the probe request is still out.
        pool_box["pool"].mark("a", "depleted", at=time.time() + 5, message="credits depleted")
        return 200, OK_200

    sw = _switcher(prober)
    _enroll(sw, tmp_path, "a", KEY_A)
    pool = sw.credit_keys
    pool_box["pool"] = pool
    pool.mark("a", "free-tier", at=time.time() - 60, message="old free tier")
    assert pool.probe("a", force=True)["result"] == "ok"
    state = pool.read_state("a")
    assert "freeTierAt" not in state  # older than the probe: cleared
    assert "depletedAt" in state  # newer than the probe: kept
    assert pool.key_status("a")["status"] == STATUS_DEPLETED


# ----------------------------------------------------------------------
# Review regressions: ordering of evidence and charges
# ----------------------------------------------------------------------


def test_late_failure_report_does_not_replace_newer_evidence_of_the_same_kind(temp_home, tmp_path):
    sw = _switcher()
    _enroll(sw, tmp_path, "a", KEY_A)
    pool = sw.credit_keys
    base = time.time() + 60  # evidence must postdate enrollment
    t1, t2, t3 = base, base + 60, base + 120
    pool.mark("a", "free-tier", at=t3, message="newest free tier")
    pool.mark("a", "ok", at=t2)
    assert pool.key_status("a", harvest=False)["status"] == STATUS_FREE_TIER
    # A delayed report of an older failure arrives last; it must not pull freeTierAt back
    # behind the success and return the key to rotation.
    pool.mark("a", "free-tier", at=t1, message="old free tier")
    state = pool.read_state("a")
    assert gc._parse_iso(state["freeTierAt"]) == pytest.approx(t3)
    assert state["freeTierMessage"] == "newest free tier"
    assert pool.key_status("a", harvest=False)["status"] == STATUS_FREE_TIER
    # Successes do not move backward either.
    pool.mark("a", "ok", at=t1)
    assert gc._parse_iso(pool.read_state("a")["okAt"]) == pytest.approx(t2)
    pool.mark("a", "depleted", at=t3)
    pool.mark("a", "depleted", at=t1)
    assert gc._parse_iso(pool.read_state("a")["depletedAt"]) == pytest.approx(t3)


def test_upsert_never_moves_a_final_charge_backward(temp_home, tmp_path):
    sw = _switcher()
    _enroll(sw, tmp_path, "a", KEY_A)
    pool = sw.credit_keys
    created = _iso(time.time() - 120)
    completed = _iso(time.time() - 60)
    partial = {"id": "oc:m1", "at": created, "model": "gemini-4-neon", "inputTokens": 1000,
               "costUsd": 0.003, "source": "opencode"}
    final = {"id": "oc:m1", "at": completed, "model": "gemini-4-neon", "inputTokens": 1_000_000,
             "costUsd": 3.0, "source": "opencode", "final": True}
    pool.add_entries("a", [final], upsert=True)
    # A slower scan that read the message mid-stream writes after the final charge landed.
    pool.add_entries("a", [partial], upsert=True)
    pool.add_entries("a", [partial], replace_ids=["oc:m1"])
    (entry,) = pool.read_ledger("a")["entries"]
    assert entry["costUsd"] == pytest.approx(3.0)
    assert entry["at"] == completed and entry["final"] is True
    # Growth still lands: a partial charge is replaced by a larger read and then the final one.
    pool.add_entries("a", [{**partial, "id": "oc:m2"}], upsert=True)
    pool.add_entries("a", [{**partial, "id": "oc:m2", "inputTokens": 5000, "costUsd": 0.015}], upsert=True)
    assert pool.read_ledger("a")["entries"][1]["inputTokens"] == 5000
    pool.add_entries("a", [{**final, "id": "oc:m2"}], upsert=True)
    assert pool.read_ledger("a")["entries"][1]["costUsd"] == pytest.approx(3.0)


def test_request_spanning_the_reset_is_charged_once_to_the_cycle_it_completed_in(temp_home, tmp_path):
    sw = _switcher()
    # A reset two days out, so the post-reset turns postdate enrollment and count as evidence.
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    reset_dt = today + timedelta(days=2)
    reset = reset_dt.timestamp()
    _enroll(sw, tmp_path, "a", KEY_A, reset_day=reset_dt.day)
    pool = sw.credit_keys
    db = pool.xdg_dir("a") / "data" / "opencode" / "opencode.db"
    _init_opencode_db(db)
    created_ms = int((reset - 3600) * 1000)
    model = {"providerID": "gemini-credits", "id": "gemini-4-neon"}
    _insert_message(
        db,
        msg_id="span",
        created_ms=created_ms,
        data={"model": model, "time": {"created": created_ms}, "tokens": {"input": 100_000, "output": 0}},
    )
    # A message that finished before the reset belongs to the old cycle and stays there.
    _insert_message(
        db,
        msg_id="old",
        seq=2,
        created_ms=created_ms - 60_000,
        data={"model": model, "finish": "stop", "time": {"completed": created_ms - 30_000},
              "tokens": {"input": 1_000_000, "output": 0}},
    )
    pool.harvest("a", now=reset - 1800)
    row = pool.registry()["keys"]["a"]
    assert pool.cycle_spend("a", row, reset - 1800)["spentUsd"] == pytest.approx(3.3)

    # The request finishes after the reset, then fails on a 402 in a later turn.
    completed_ms = int((reset + 3600) * 1000)
    conn = sqlite3.connect(str(db))
    conn.execute(
        "UPDATE session_message SET data = ? WHERE id = 'span'",
        (json.dumps({"model": model, "finish": "stop", "time": {"created": created_ms, "completed": completed_ms},
                     "tokens": {"input": 1_000_000, "output": 0}}),),
    )
    conn.commit()
    conn.close()
    _insert_message(
        db,
        msg_id="err",
        seq=3,
        created_ms=created_ms + 1000,
        data={"model": model, "finish": "error", "time": {"completed": completed_ms + 1000},
              "error": {"message": "Your prepayment credits are depleted. Please go to AI Studio"}},
    )
    pool.harvest("a", now=reset + 7200)
    assert pool.cycle_spend("a", row, reset + 7200)["spentUsd"] == pytest.approx(3.0)
    assert pool.cycle_spend("a", row, reset - 1800)["spentUsd"] == pytest.approx(3.0)  # only "old"
    assert sorted(e["id"] for e in pool.read_ledger("a")["entries"]) == ["oc:old", "oc:span"]
    assert gc._parse_iso(pool.read_state("a")["depletedAt"]) == pytest.approx(completed_ms / 1000 + 1)


def test_watchdog_harvests_once_after_a_short_run_exits(temp_home, tmp_path, monkeypatch):
    monkeypatch.setattr(gc, "WATCH_INTERVAL_S", 60.0)
    sw = _switcher(FakeProber((200, OK_200)))
    _enroll(sw, tmp_path, "a", KEY_A)
    pool = sw.credit_keys
    pool.probe("a")
    message = {"model": {"providerID": "gemini-credits", "id": "gemini-4-neon"}, "finish": "stop",
               "tokens": {"input": 1_000_000, "output": 0}}
    body = f"""
    import json, os, sqlite3, time
    from pathlib import Path
    db = Path(os.environ["XDG_DATA_HOME"]) / "opencode" / "opencode.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE IF NOT EXISTS session_message (id TEXT PRIMARY KEY, session_id TEXT, seq INTEGER, type TEXT, time_created INTEGER, time_updated INTEGER, data TEXT)")
    now = int(time.time() * 1000)
    data = json.loads({json.dumps(json.dumps(message))})
    data["time"] = {{"completed": now}}
    conn.execute("INSERT INTO session_message VALUES ('m1', 's1', 1, 'assistant', ?, ?, ?)", (now, now, json.dumps(data)))
    conn.commit(); conn.close()
    """
    quick = tmp_path / "bin" / "quick"
    quick.parent.mkdir(parents=True, exist_ok=True)
    quick.write_text(f"#!{sys.executable}\n{textwrap.dedent(body)}", encoding="utf-8")
    quick.chmod(0o755)
    started = time.monotonic()
    assert pool.run("a", str(quick), ["run", "hi"], quiet=True) == 0
    assert time.monotonic() - started < 30  # exited well before the first periodic check
    ids = [e["id"] for e in pool.read_ledger("a")["entries"]]
    assert "oc:m1" in ids


# ----------------------------------------------------------------------
# Review regressions, second round
# ----------------------------------------------------------------------


def _neon_success(db: Path, msg_id: str, ts_ms: int, *, seq: int = 1) -> None:
    _insert_message(
        db,
        msg_id=msg_id,
        seq=seq,
        created_ms=ts_ms,
        data={"model": {"providerID": "gemini-credits", "id": "gemini-4-neon"}, "finish": "stop",
              "time": {"completed": ts_ms}, "tokens": {"input": 1_000_000, "output": 0}},
    )


def test_missing_history_after_use_reads_as_spend_unreadable(temp_home, tmp_path):
    sw = _switcher()
    _enroll(sw, tmp_path, "a", KEY_A)
    _enroll(sw, tmp_path, "b", KEY_B)
    pool = sw.credit_keys
    # A key that has never run has no history and that is fine.
    pool.mark("b", "ok", at=time.time() + 1)
    assert pool.key_status("b")["status"] == STATUS_OK
    pool.mark("a", "ok", at=time.time() + 1)
    db = pool.xdg_dir("a") / "data" / "opencode" / "opencode.db"
    _init_opencode_db(db)
    _neon_success(db, "m1", int(time.time() * 1000))
    assert pool.key_status("a")["status"] == STATUS_OK
    assert pool.key_status("a")["spentUsd"] == pytest.approx(3.0)
    # The database disappears after use: spend can no longer be counted.
    for suffix in ("", "-wal", "-shm"):
        Path(str(db) + suffix).unlink(missing_ok=True)
    row = pool.key_status("a")
    assert row["status"] == STATUS_SPEND_UNKNOWN and row["usable"] is False
    # A symlink in its place is refused too, even for a key that never ran.
    other = tmp_path / "elsewhere.db"
    _init_opencode_db(other)
    db.symlink_to(other)
    assert pool.key_status("a")["status"] == STATUS_SPEND_UNKNOWN
    db_b = pool.xdg_dir("b") / "data" / "opencode" / "opencode.db"
    db_b.parent.mkdir(parents=True, exist_ok=True)
    db_b.symlink_to(other)
    assert pool.key_status("b")["status"] == STATUS_SPEND_UNKNOWN


def test_older_harvest_cannot_move_ok_backward_and_revive_a_cleared_failure(temp_home, tmp_path, monkeypatch):
    sw = _switcher()
    _enroll(sw, tmp_path, "a", KEY_A)
    pool = sw.credit_keys
    base = time.time() + 10  # evidence must postdate enrollment
    pool.mark("a", "invalid-key", at=base)
    db = pool.xdg_dir("a") / "data" / "opencode" / "opencode.db"
    _init_opencode_db(db)
    _neon_success(db, "m1", int((base + 10) * 1000))

    # Another process records a newer failure and a newer success that clears it, just
    # before this harvest saves its (older) success time.
    armed = {"on": False}
    real_add, real_key_lock = pool.add_entries, pool._key_lock

    def add_entries(*a, **k):
        out = real_add(*a, **k)
        armed["on"] = True
        return out

    def key_lock(key_id):
        if armed["on"]:
            armed["on"] = False
            pool.mark("a", "invalid-key", at=base + 20)
            pool.mark("a", "ok", at=base + 30)
        return real_key_lock(key_id)

    monkeypatch.setattr(pool, "add_entries", add_entries)
    monkeypatch.setattr(pool, "_key_lock", key_lock)
    pool.harvest("a")
    assert gc._parse_iso(pool.read_state("a")["okAt"]) == pytest.approx(base + 30)
    assert pool.key_status("a", harvest=False)["status"] == STATUS_OK


def test_run_rechecks_the_key_under_its_launch_lock(temp_home, tmp_path, monkeypatch):
    sw = _switcher()
    _enroll(sw, tmp_path, "a", KEY_A)
    pool = sw.credit_keys
    pool.mark("a", "ok", at=time.time() + 1)
    assert pool.key_status("a")["usable"] is True
    launched = []
    monkeypatch.setattr(gc.subprocess, "Popen", lambda *a, **k: launched.append(a) or object())
    monkeypatch.setattr(pool, "_watch", lambda key_id, child: 0)
    real_run = pool.run

    def rotated_then_run(*a, **k):
        # `keys add --replace` lands between the caller's check and the launch lock.
        pool.enroll("a", _key_file(tmp_path, "rotated", KEY_B), replace=True)
        return real_run(*a, **k)

    monkeypatch.setattr(pool, "run", rotated_then_run)
    with pytest.raises(SystemExit) as exc:
        sw._run_on_credit_key("a", sys.executable, [], fail_closed=True, quiet=True)
    assert exc.value.code == 3
    assert launched == []
    with pytest.raises(gc.ClaudeSwitchError, match="unknown"):
        sw._run_on_credit_key("a", sys.executable, [], fail_closed=False, quiet=True)
    assert launched == []
