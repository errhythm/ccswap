"""Tests for ccswap.fleet_t3 (read-only cross-machine T3 fleet audit)."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import pytest

from ccswap import fleet_t3


def _make_host(
    target: str,
    *,
    env_id: str,
    label: str | None = None,
    reachable: bool = True,
    error: str | None = None,
    db_status: str = "ok",
    db_error: str | None = None,
    cpus: int = 16,
    cpu_util: float | None = 0.10,
    mem_avail_gb: float = 20.0,
    mem_total_gb: float = 32.0,
    disk_gb: float = 200.0,
    projects: list[dict] | None = None,
    unregistered: list[dict] | None = None,
    providers: dict | None = None,
    lb: dict | None = None,
    default_model: dict | None = None,
    keeper_connected: bool = True,
    is_keeper: bool = False,
    server_version: str = "0.1.19",
) -> dict:
    if not reachable:
        return {
            "target": target,
            "reachable": False,
            "error": error or "ssh: connect refused",
            "dbStatus": "unknown",
        }
    return {
        "target": target,
        "reachable": True,
        "error": None,
        "hostname": target,
        "label": label or target,
        "os": "Linux" if "t3-" in target else "Darwin",
        "arch": "x86_64" if "t3-" in target else "arm64",
        "home": "/home/u" if "t3-" in target else "/Users/u",
        "environmentId": env_id,
        "serverVersion": server_version,
        "resources": {
            "cpuCount": cpus,
            "cpuUtilization": cpu_util,
            "totalMemoryBytes": int(mem_total_gb * 1024**3),
            "availableMemoryBytes": int(mem_avail_gb * 1024**3),
            "diskFreeBytes": int(disk_gb * 1024**3),
        },
        "defaultModelSelection": default_model or {"instanceId": "antigravity", "model": "gemini-4-neon"},
        "providers": providers
        or {
            "antigravity": {"driver": "antigravity", "enabled": True},
            "claudeAgent": {"driver": "claudeAgent", "enabled": True},
            "codex": {"driver": "codex", "enabled": True},
        },
        "loadBalancing": lb,
        "keeper": {"connected": keeper_connected, "host": "office-mini" if keeper_connected else None, "isKeeper": is_keeper},
        "dbStatus": db_status,
        "dbError": db_error,
        "projects": projects or [],
        "unregisteredCheckouts": unregistered or [],
    }


def _proj(
    pid: str,
    title: str,
    ws: str,
    repo: str,
    *,
    total: int = 0,
    top: int = 0,
    exists: bool = True,
    push_disabled: bool = False,
    last_active: str = "2027-01-02T12:00:00Z",
) -> dict:
    return {
        "projectId": pid,
        "title": title,
        "workspaceRoot": ws,
        "isScratch": False,
        "git": {
            "exists": exists,
            "isGit": True,
            "canonicalRepo": repo,
            "fetchUrl": f"https://{repo}.git",
            "pushUrl": "DISABLED_never_push_to_github" if push_disabled else f"https://{repo}.git",
            "pushDisabled": push_disabled,
        },
        "activity": {
            "totalThreads": total,
            "topLevelThreads": top,
            "lastActive": last_active if total else None,
        },
    }


def test_redact_url_and_canonical_repo():
    assert fleet_t3.redact_url("https://alice:ghp_1234567890abcdef@github.com/Acme/Repo.git") == (
        "https://[redacted]@github.com/Acme/Repo.git"
    )
    assert fleet_t3.canonical_repo("git@github.com:MvanHorn/LLMail.git") == "github.com/mvanhorn/llmail"
    assert fleet_t3.canonical_repo("https://user:secret@github.com/Esper-Labs/last30days-com.git") == (
        "github.com/esper-labs/last30days-com"
    )
    assert fleet_t3.is_push_disabled("DISABLED_never_push_to_github", "https://github.com/mvanhorn/llmail.git")
    assert fleet_t3.is_push_disabled("no_push", "https://github.com/mvanhorn/llmail.git")
    assert not fleet_t3.is_push_disabled("git@github.com:mvanhorn/llmail.git", "https://github.com/mvanhorn/llmail.git")


def test_audit_catches_missing_registrations_disabled_push_and_unreachable_host():
    local = _make_host(
        "local",
        env_id="env-local",
        label="main-mbp",
        cpus=18,
        cpu_util=0.08,
        mem_avail_gb=24.2,
        mem_total_gb=68.7,
        disk_gb=72.0,
        lb={"enabled": True, "weights": {"env-t3-1": 100, "env-local": 25}},
        projects=[
            _proj("p1", "LLMail", "/Users/u/Code/llmail", "github.com/mvanhorn/llmail", total=337, top=18),
            _proj("p2", "LLMfind", "/Users/u/code/LLMfind", "github.com/mvanhorn/llmfind", total=58, top=5),
            _proj("p3", "last30days web", "/Users/u/code/last30days-com", "github.com/esper-labs/last30days-com", total=51, top=5),
            _proj("p4", "Closeup", "/Users/u/closeup", "github.com/mvanhorn/llmrec", total=10, top=2),
        ],
    )
    t3_1 = _make_host(
        "t3-1",
        env_id="env-t3-1",
        label="t3-1",
        cpus=32,
        cpu_util=0.0,
        mem_avail_gb=23.3,
        mem_total_gb=31.2,
        disk_gb=2600.0,
        keeper_connected=False,
        projects=[],
        unregistered=[
            {
                "path": "/home/u/code/llmail",
                "name": "llmail",
                "git": {
                    "exists": True,
                    "isGit": True,
                    "canonicalRepo": "github.com/mvanhorn/llmail",
                    "fetchUrl": "https://github.com/mvanhorn/llmail.git",
                    "pushUrl": "DISABLED_never_push_to_github",
                    "pushDisabled": True,
                },
            }
        ],
    )
    t3_2 = _make_host("t3-2", env_id="env-t3-2", reachable=False, error="Could not resolve hostname t3-2")

    report = fleet_t3.build_audit_report([local, t3_1, t3_2], days=7, excludes={"closeup"})

    # Excluded repo is omitted; top 3 remain in activity order.
    repo_keys = [r["repo"] for r in report["repos"]]
    assert repo_keys == [
        "github.com/mvanhorn/llmail",
        "github.com/mvanhorn/llmfind",
        "github.com/esper-labs/last30days-com",
    ]

    # LLMail on t3-1 is checkout only + pushDisabled, and remediation picks -t3 path.
    llmail_row = report["repos"][0]
    assert llmail_row["cells"]["local"]["status"] == "registered"
    assert llmail_row["cells"]["t3-1"]["status"] == "checkout only"
    assert llmail_row["cells"]["t3-1"]["pushDisabled"] is True
    assert llmail_row["cells"]["t3-2"]["status"] == "unknown"

    # Unreachable t3-2 must NOT produce missing remediation entries.
    remediation_hosts = {item["host"] for item in report["remediation"]}
    assert "t3-2" not in remediation_hosts

    llmail_fix = next(i for i in report["remediation"] if i["repo"] == "github.com/mvanhorn/llmail" and i["host"] == "t3-1")
    assert llmail_fix["action"] == "clone_and_register"
    assert llmail_fix["destinationPath"] == "/home/u/code/llmail-t3"

    # Keeper gap on t3-1 and unreachable t3-2 appear in findings.
    assert any("t3-1: ccswap keeper not connected" in f for f in report["findings"])
    assert any("t3-2: unreachable" in f for f in report["findings"])

    rendered = fleet_t3.format_audit_report(report)
    assert "checkout [no-push]" in rendered
    assert "unknown" in rendered
    assert "estimated" in rendered.lower()


def test_aggregates_activity_across_all_reachable_hosts_and_dedupes_env_id():
    local = _make_host(
        "local",
        env_id="env-local",
        projects=[_proj("p1", "RepoA", "/Users/u/code/a", "github.com/u/a", total=2, top=1)],
    )
    local_alias = _make_host(
        "main-mbp",
        env_id="env-local",
        projects=[_proj("p1", "RepoA", "/Users/u/code/a", "github.com/u/a", total=2, top=1)],
    )
    remote = _make_host(
        "t3-1",
        env_id="env-t3-1",
        projects=[_proj("p2", "RepoA", "/home/u/code/a", "github.com/u/a", total=10, top=4)],
    )
    report = fleet_t3.build_audit_report([local_alias, local, remote], days=7)
    assert [h["target"] for h in report["hosts"]] == ["local", "t3-1"]
    assert report["repos"][0]["totalThreads"] == 12
    assert report["repos"][0]["topLevelThreads"] == 5


def test_unreadable_db_reports_unknown_cells():
    local = _make_host(
        "local",
        env_id="env-local",
        projects=[_proj("p1", "RepoA", "/Users/u/code/a", "github.com/u/a", total=5, top=2)],
    )
    broken_db = _make_host("t3-1", env_id="env-t3-1", db_status="unknown", db_error="database is locked")
    report = fleet_t3.build_audit_report([local, broken_db], days=7)
    assert report["repos"][0]["cells"]["t3-1"]["status"] == "unknown"
    assert not any(r["host"] == "t3-1" for r in report["remediation"])


def test_probe_script_reads_live_sqlite_ro_without_immutable(tmp_path: Path):
    home = tmp_path / "home"
    t3_home = home / ".t3"
    userdata = t3_home / "userdata"
    userdata.mkdir(parents=True)
    (userdata / "environment-id").write_text("env-test-1\n", encoding="utf-8")
    (userdata / "server-runtime.json").write_text(json.dumps({"serverVersion": "0.1.19"}), encoding="utf-8")
    (userdata / "settings.json").write_text(json.dumps({"environmentName": "test-box"}), encoding="utf-8")

    # Create a real git repo with credentials in fetch URL and disabled push URL.
    repo_dir = home / "code" / "demo"
    repo_dir.mkdir(parents=True)
    subprocess.run(["git", "init", str(repo_dir)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(
        ["git", "-C", str(repo_dir), "remote", "add", "origin", "https://alice:ghp_secret1234567890@github.com/mvanhorn/demo.git"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(repo_dir), "remote", "set-url", "--push", "origin", "DISABLED_never_push_to_github"],
        check=True,
    )

    db_path = userdata / "statev2.sqlite"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE projection_projects (project_id TEXT, title TEXT, workspace_root TEXT, deleted_at TEXT)")
    conn.execute(
        "CREATE TABLE orchestration_v2_projection_threads "
        "(thread_id TEXT, project_id TEXT, updated_at TEXT, deleted_at TEXT, payload_json TEXT)"
    )
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    conn.execute("INSERT INTO projection_projects VALUES ('p1', 'Demo', ?, NULL)", (str(repo_dir),))
    conn.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES ('t1', 'p1', ?, NULL, '{}')",
        (now_iso,),
    )
    conn.commit()
    conn.close()

    env = dict(os.environ, HOME=str(home), T3CODE_HOME=str(t3_home))
    proc = subprocess.run(
        [sys.executable, "-", json.dumps({"days": 7, "codeRoots": ["code"]})],
        input=fleet_t3.PROBE_SCRIPT,
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    line = next(row for row in proc.stdout.splitlines() if row.startswith(fleet_t3.RESULT_PREFIX))
    data = json.loads(line[len(fleet_t3.RESULT_PREFIX):])

    assert data["environmentId"] == "env-test-1"
    assert data["dbStatus"] == "ok"
    assert len(data["projects"]) == 1
    p = data["projects"][0]
    assert p["git"]["canonicalRepo"] == "github.com/mvanhorn/demo"
    assert "ghp_secret" not in p["git"]["fetchUrl"]
    assert p["git"]["pushDisabled"] is True
    assert p["activity"]["totalThreads"] == 1
    assert p["activity"]["topLevelThreads"] == 1
    # Ensure probe never uses immutable=1.
    assert "immutable=1" not in fleet_t3.PROBE_SCRIPT


def test_cli_fleet_audit_json(capsys):
    from ccswap import cli

    fake_report = fleet_t3.build_audit_report(
        [
            _make_host(
                "local",
                env_id="env-local",
                projects=[_proj("p1", "LLMail", "/Users/u/Code/llmail", "github.com/mvanhorn/llmail", total=5, top=2)],
            ),
            _make_host("t3-2", env_id="env-t3-2", reachable=False, error="Connection timed out"),
        ],
        days=7,
    )
    with mock.patch.object(fleet_t3, "run_fleet_audit", return_value=fake_report):
        with pytest.raises(SystemExit) as exc:
            cli._fleet_command(["audit", "--hosts", "local,t3-2", "--days", "7", "--json"])
    assert exc.value.code == 0
    out = json.loads(capsys.readouterr().out)
    assert out["repos"][0]["cells"]["t3-2"]["status"] == "unknown"


def test_parse_host_list_rejects_flag_injection():
    with pytest.raises(ValueError):
        fleet_t3.parse_host_list(["-oProxyCommand=evil"])
    assert fleet_t3.parse_host_list(["local,t3-1", "t3-1,office-mini"]) == ["local", "t3-1", "office-mini"]

