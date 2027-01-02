"""Read-only cross-machine audit of T3 Code fleet load balancing and repo parity.

Probes the local machine and configured SSH hosts in parallel using a small
stdlib-only Python 3.9+ probe sent over ``ssh -T -o BatchMode=yes``, then:

- Aggregates recent T3 thread activity across all reachable hosts by canonical
  Git repository identity.
- Builds a repo x host coverage matrix distinguishing ``registered``,
  ``checkout only``, ``missing``, ``push disabled``, ``workspace missing``,
  and ``unknown`` (for unreachable hosts or unreadable SQLite WAL state).
- Estimates T3 load-balancing eligibility from local ``client-settings.json``
  weights and live CPU/memory snapshots (explicitly labeled as estimated).
- Emits a structured, read-only remediation plan for T3's ``t3_project_clone``
  and ``t3_project_create`` tools. Never writes to T3's ``statev2.sqlite`` and
  never modifies existing checkouts or disabled push remotes.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from ccswap import keeper

RESULT_PREFIX = "CCSWAP_FLEET_RESULT "
DEFAULT_DAYS = 7
DEFAULT_TIMEOUT_S = 20
DEFAULT_SSH_CONNECT_TIMEOUT_S = 8
DEFAULT_CODE_ROOTS = ("code", "Code")
LOW_DISK_BYTES = 50 * 1024**3
LOW_MEM_RATIO = 0.15

_URL_CREDS_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^\s/@]+)@")
_TOKEN_RE = re.compile(
    r"\b(?:gh[pousr]_|github_pat_|glpat-|sk-|sk_live_|xox[abprs]-)[\w-]{8,}"
)
_SSH_SCP_RE = re.compile(r"^(?:(?P<user>[^@/\s]+)@)?(?P<host>[A-Za-z0-9._-]+):(?P<path>.+)$")
_SSH_HOST_RE = re.compile(r"^[A-Za-z0-9._@:-]+$")
_DISABLED_PUSH_RE = re.compile(r"^(?:disabled\b|no[_-]?push\b|none$)", re.IGNORECASE)

# Stdlib-only Python 3.9+ probe sent via stdin to `python3 -` on remote hosts
# (and executed directly in-process when auditing `local`).
PROBE_SCRIPT = r'''
import datetime
import json
import os
import platform
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

RESULT_PREFIX = "CCSWAP_FLEET_RESULT "
_URL_CREDS_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^\s/@]+)@")
_TOKEN_RE = re.compile(r"\b(?:gh[pousr]_|github_pat_|glpat-|sk-|sk_live_|xox[abprs]-)[\w-]{8,}")
_SSH_SCP_RE = re.compile(r"^(?:(?P<user>[^@/\s]+)@)?(?P<host>[A-Za-z0-9._-]+):(?P<path>.+)$")
_DISABLED_PUSH_RE = re.compile(r"^(?:disabled\b|no[_-]?push\b|none$)", re.IGNORECASE)


def redact_url(url):
    if not url:
        return ""
    text = _URL_CREDS_RE.sub(r"\1[redacted]@", url.strip())
    return _TOKEN_RE.sub("[redacted]", text)


def canonical_repo(url):
    if not url:
        return None
    raw = url.strip()
    if "://" in raw:
        parts = urlsplit(raw)
        host = (parts.hostname or "").lower()
        path = parts.path.strip("/")
    else:
        m = _SSH_SCP_RE.match(raw)
        if not m:
            return None
        host = m.group("host").lower()
        path = m.group("path").strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    if not host or not path or "/" not in path:
        return None
    return f"{host}/{path.lower()}"


def is_push_disabled(push_url, fetch_url):
    if not push_url:
        return bool(fetch_url)
    raw = push_url.strip()
    if _DISABLED_PUSH_RE.match(raw):
        return True
    if "://" not in raw and not _SSH_SCP_RE.match(raw) and not raw.startswith("/"):
        return True
    return False


def git_cmd(path, args):
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        proc = subprocess.run(
            ["git", "-C", str(path)] + args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=3,
            env=env,
        )
        return proc.returncode, proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None, ""


def inspect_git_dir(path):
    p = Path(path)
    if not p.exists():
        return {"exists": False, "isGit": False, "canonicalRepo": None, "fetchUrl": "", "pushUrl": "", "pushDisabled": False}
    rc, fetch = git_cmd(p, ["remote", "get-url", "origin"])
    if rc != 0:
        is_git = (p / ".git").exists()
        return {"exists": True, "isGit": is_git, "canonicalRepo": None, "fetchUrl": "", "pushUrl": "", "pushDisabled": False}
    rc_p, push = git_cmd(p, ["remote", "get-url", "--push", "origin"])
    push_raw = push if rc_p == 0 else ""
    return {
        "exists": True,
        "isGit": True,
        "canonicalRepo": canonical_repo(fetch),
        "fetchUrl": redact_url(fetch),
        "pushUrl": redact_url(push_raw),
        "pushDisabled": is_push_disabled(push_raw, fetch),
    }


def read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def sample_cpu_and_memory():
    cpu_count = os.cpu_count() or 0
    cpu_util = None
    mem_total = None
    mem_avail = None
    system = platform.system()
    if system == "Linux":
        try:
            def _read_stat():
                line = Path("/proc/stat").read_text().splitlines()[0]
                nums = [int(x) for x in line.split()[1:]]
                idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
                return idle, sum(nums)
            i1, t1 = _read_stat()
            time.sleep(0.12)
            i2, t2 = _read_stat()
            dt = t2 - t1
            if dt > 0:
                cpu_util = max(0.0, min(1.0, 1.0 - (i2 - i1) / float(dt)))
        except (OSError, ValueError, IndexError):
            pass
        try:
            info = {}
            for line in Path("/proc/meminfo").read_text().splitlines():
                k, _, rest = line.partition(":")
                parts = rest.strip().split()
                if parts and parts[0].isdigit():
                    info[k] = int(parts[0]) * 1024
            mem_total = info.get("MemTotal")
            mem_avail = info.get("MemAvailable")
        except OSError:
            pass
    elif system == "Darwin":
        try:
            proc = subprocess.run(["ps", "-A", "-o", "%cpu="], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=3)
            if proc.returncode == 0 and cpu_count > 0:
                total_pct = sum(float(x) for x in proc.stdout.split() if x.strip())
                cpu_util = max(0.0, min(1.0, total_pct / (100.0 * cpu_count)))
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        try:
            p1 = subprocess.run(["sysctl", "-n", "hw.memsize"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=2)
            if p1.returncode == 0 and p1.stdout.strip().isdigit():
                mem_total = int(p1.stdout.strip())
            p2 = subprocess.run(["vm_stat"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=2)
            if p2.returncode == 0:
                lines = p2.stdout.splitlines()
                page_size = 16384
                if lines:
                    m = re.search(r"page size of (\d+) bytes", lines[0])
                    if m:
                        page_size = int(m.group(1))
                pages = {}
                for line in lines[1:]:
                    k, _, v = line.partition(":")
                    v = v.strip().rstrip(".")
                    if v.isdigit():
                        pages[k.strip()] = int(v)
                avail_pages = (
                    pages.get("Pages free", 0)
                    + pages.get("Pages inactive", 0)
                    + pages.get("Pages speculative", 0)
                    + pages.get("Pages purgeable", 0)
                )
                if avail_pages > 0:
                    mem_avail = avail_pages * page_size
                    if mem_total is not None:
                        mem_avail = min(mem_avail, mem_total)
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    return {
        "cpuCount": cpu_count,
        "cpuUtilization": round(cpu_util, 4) if cpu_util is not None else None,
        "totalMemoryBytes": mem_total,
        "availableMemoryBytes": mem_avail,
    }


def collect(days, code_roots):
    home = Path.home()
    t3_home = Path(os.environ.get("T3CODE_HOME") or (home / ".t3")).expanduser()
    userdata = t3_home / "userdata"

    env_id = None
    try:
        raw_id = (userdata / "environment-id").read_text(encoding="utf-8").strip()
        if raw_id:
            env_id = raw_id
    except OSError:
        pass

    runtime = read_json(userdata / "server-runtime.json") or {}
    settings = read_json(userdata / "settings.json") or {}
    client_settings = read_json(userdata / "client-settings.json")
    backup_root = Path(os.environ.get("CCSWAP_BACKUP_DIR") or (home / ".claude-swap-backup")).expanduser()
    keeper_client = read_json(backup_root / "keeper-client.json")
    is_keeper = (backup_root / "keeper").is_dir()

    resources = sample_cpu_and_memory()
    try:
        resources["diskFreeBytes"] = shutil.disk_usage(home).free
    except OSError:
        resources["diskFreeBytes"] = None

    providers = {}
    raw_instances = settings.get("providerInstances")
    if isinstance(raw_instances, dict):
        for inst_id, cfg in raw_instances.items():
            if not isinstance(cfg, dict):
                continue
            enabled = cfg.get("enabled", True) is not False
            sub_cfg = cfg.get("config")
            if isinstance(sub_cfg, dict) and sub_cfg.get("enabled") is False:
                enabled = False
            providers[inst_id] = {
                "driver": cfg.get("driver") or inst_id,
                "enabled": enabled,
            }
    for default_inst in ("claudeAgent", "codex"):
        if default_inst not in providers:
            providers[default_inst] = {"driver": default_inst, "enabled": True}

    db_path = userdata / "statev2.sqlite"
    db_status = "ok"
    db_error = None
    projects = []
    registered_inodes = set()
    registered_paths = set()
    cutoff = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    if not db_path.is_file():
        db_status = "unknown"
        db_error = "statev2.sqlite not found"
    else:
        conn = None
        try:
            uri = f"file:{quote(str(db_path))}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=2.0, isolation_level=None)
            conn.execute("PRAGMA busy_timeout = 2000")
            conn.execute("PRAGMA query_only = ON")
            conn.execute("BEGIN DEFERRED")
            try:
                proj_rows = conn.execute(
                    "SELECT project_id, title, workspace_root FROM projection_projects WHERE deleted_at IS NULL"
                ).fetchall()
                activity_rows = conn.execute(
                    """
                    SELECT project_id,
                           COUNT(*) as total_threads,
                           SUM(CASE WHEN json_valid(payload_json)
                                    AND json_extract(payload_json, '$.lineage.relationshipToParent') IS NULL
                                    THEN 1 ELSE 0 END) as top_level_threads,
                           MAX(updated_at) as last_active
                    FROM orchestration_v2_projection_threads
                    WHERE deleted_at IS NULL AND updated_at >= ?
                    GROUP BY project_id
                    """,
                    (cutoff,),
                ).fetchall()
            finally:
                conn.execute("ROLLBACK")
            activity_by_pid = {
                pid: {"totalThreads": int(tot or 0), "topLevelThreads": int(top or 0), "lastActive": last}
                for pid, tot, top, last in activity_rows
            }
            for pid, title, ws_root in proj_rows:
                ws_path = Path(ws_root)
                registered_paths.add(os.path.normpath(ws_root))
                try:
                    st = ws_path.stat()
                    registered_inodes.add((st.st_dev, st.st_ino))
                except OSError:
                    pass
                is_scratch = os.path.normpath(ws_root) == os.path.normpath(str(t3_home / "scratch")) or title == "No project"
                git_info = {"exists": ws_path.exists(), "isGit": False, "canonicalRepo": None, "fetchUrl": "", "pushUrl": "", "pushDisabled": False} if is_scratch else inspect_git_dir(ws_path)
                act = activity_by_pid.get(pid, {"totalThreads": 0, "topLevelThreads": 0, "lastActive": None})
                projects.append({
                    "projectId": pid,
                    "title": title,
                    "workspaceRoot": ws_root,
                    "isScratch": is_scratch,
                    "git": git_info,
                    "activity": act,
                })
        except sqlite3.Error as exc:
            db_status = "unknown"
            db_error = str(exc)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

    unregistered = []
    seen_roots = set()
    seen_checkouts = set(registered_inodes)
    for root_name in code_roots:
        root_dir = home / root_name
        try:
            st = root_dir.stat()
        except OSError:
            continue
        rkey = (st.st_dev, st.st_ino)
        if rkey in seen_roots:
            continue
        seen_roots.add(rkey)
        try:
            entries = sorted(root_dir.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for entry in entries:
            if entry.name.startswith(".") or not entry.is_dir():
                continue
            if os.path.normpath(str(entry)) in registered_paths:
                continue
            try:
                est = entry.stat()
            except OSError:
                continue
            ckey = (est.st_dev, est.st_ino)
            if ckey in seen_checkouts:
                continue
            if not (entry / ".git").exists():
                continue
            seen_checkouts.add(ckey)
            git_info = inspect_git_dir(entry)
            if git_info.get("canonicalRepo"):
                unregistered.append({
                    "path": str(entry),
                    "name": entry.name,
                    "git": git_info,
                })

    lb = None
    if isinstance(client_settings, dict):
        lb = {
            "enabled": bool(client_settings.get("loadBalancingEnabled", False)),
            "weights": client_settings.get("loadBalancingWeights") if isinstance(client_settings.get("loadBalancingWeights"), dict) else {},
        }

    return {
        "hostname": socket.gethostname(),
        "label": settings.get("environmentName") or socket.gethostname(),
        "os": platform.system(),
        "arch": platform.machine(),
        "home": str(home),
        "environmentId": env_id,
        "serverVersion": runtime.get("serverVersion"),
        "resources": resources,
        "defaultModelSelection": settings.get("defaultModelSelection"),
        "providers": providers,
        "loadBalancing": lb,
        "keeper": {
            "connected": isinstance(keeper_client, dict) and bool(keeper_client.get("host")),
            "host": keeper_client.get("host") if isinstance(keeper_client, dict) else None,
            "isKeeper": is_keeper,
        },
        "dbStatus": db_status,
        "dbError": db_error,
        "projects": projects,
        "unregisteredCheckouts": unregistered,
    }


if __name__ == "__main__":
    cfg = json.loads(sys.argv[1]) if len(sys.argv) > 1 else {}
    data = collect(int(cfg.get("days", 7)), list(cfg.get("codeRoots", ["code", "Code"])))
    print(RESULT_PREFIX + json.dumps(data), flush=True)
'''


def redact_url(url: str) -> str:
    if not url:
        return ""
    text = _URL_CREDS_RE.sub(r"\1[redacted]@", url.strip())
    return _TOKEN_RE.sub("[redacted]", text)


def canonical_repo(url: str) -> str | None:
    if not url:
        return None
    raw = url.strip()
    if "://" in raw:
        parts = urlsplit(raw)
        host = (parts.hostname or "").lower()
        path = parts.path.strip("/")
    else:
        match = _SSH_SCP_RE.match(raw)
        if not match:
            return None
        host = match.group("host").lower()
        path = match.group("path").strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    if not host or not path or "/" not in path:
        return None
    return f"{host}/{path.lower()}"


def is_push_disabled(push_url: str, fetch_url: str) -> bool:
    if not push_url:
        return bool(fetch_url)
    raw = push_url.strip()
    if _DISABLED_PUSH_RE.match(raw):
        return True
    if "://" not in raw and not _SSH_SCP_RE.match(raw) and not raw.startswith("/"):
        return True
    return False


def _validate_host(host: str) -> str:
    cleaned = host.strip()
    if not cleaned or cleaned.startswith("-") or not _SSH_HOST_RE.match(cleaned):
        raise ValueError(f"invalid host name: {host!r}")
    return cleaned


def default_hosts() -> list[str]:
    hosts = ["local"]
    cfg = keeper.client_config()
    if isinstance(cfg, dict):
        keeper_host = cfg.get("host")
        if isinstance(keeper_host, str) and keeper_host.strip() and keeper_host.strip() != "local":
            hosts.append(keeper_host.strip())
    return hosts


def parse_host_list(raw_hosts: list[str] | None) -> list[str]:
    if not raw_hosts:
        return default_hosts()
    seen: set[str] = set()
    result: list[str] = []
    for item in raw_hosts:
        for part in item.split(","):
            part = part.strip()
            if not part:
                continue
            validated = _validate_host(part)
            if validated not in seen:
                seen.add(validated)
                result.append(validated)
    return result or ["local"]


def parse_exclude_set(raw_excludes: list[str] | None) -> set[str]:
    out: set[str] = set()
    if not raw_excludes:
        return out
    for item in raw_excludes:
        for part in item.split(","):
            cleaned = part.strip().lower()
            if cleaned:
                out.add(cleaned)
    return out


def probe_host(
    target: str,
    *,
    days: int = DEFAULT_DAYS,
    code_roots: tuple[str, ...] = DEFAULT_CODE_ROOTS,
    timeout: int = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """Run the read-only probe locally or over SSH for one host."""
    cfg_json = json.dumps({"days": days, "codeRoots": list(code_roots)})
    if target == "local":
        cmd = [sys.executable, "-", cfg_json]
    else:
        safe_target = _validate_host(target)
        # Single-quote cfg_json safely for remote shell.
        quoted_cfg = "'" + cfg_json.replace("'", "'\"'\"'") + "'"
        remote_cmd = f"python3 - {quoted_cfg}"
        cmd = [
            "ssh",
            "-T",
            "-o",
            "BatchMode=yes",
            "-o",
            f"ConnectTimeout={DEFAULT_SSH_CONNECT_TIMEOUT_S}",
            "-o",
            "LogLevel=ERROR",
            safe_target,
            remote_cmd,
        ]
    try:
        proc = subprocess.run(
            cmd,
            input=PROBE_SCRIPT,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {
            "target": target,
            "reachable": False,
            "error": f"timed out after {timeout}s",
            "dbStatus": "unknown",
        }
    except OSError as exc:
        return {
            "target": target,
            "reachable": False,
            "error": str(exc),
            "dbStatus": "unknown",
        }

    for line in reversed(proc.stdout.splitlines()):
        if line.startswith(RESULT_PREFIX):
            try:
                payload = json.loads(line[len(RESULT_PREFIX):])
                if isinstance(payload, dict):
                    return {"target": target, "reachable": True, "error": None, **payload}
            except ValueError as exc:
                return {
                    "target": target,
                    "reachable": False,
                    "error": f"invalid probe JSON: {exc}",
                    "dbStatus": "unknown",
                }
    err_lines = [line.strip() for line in proc.stderr.splitlines() if line.strip()]
    detail = err_lines[-1][:180] if err_lines else f"exit {proc.returncode}"
    return {
        "target": target,
        "reachable": False,
        "error": detail,
        "dbStatus": "unknown",
    }


def _dedupe_hosts(raw_results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen_env_ids: set[str] = set()
    deduped: list[dict[str, Any]] = []
    # Keep `local` first when an SSH alias resolves to the same machine.
    ordered = sorted(raw_results, key=lambda r: (0 if r.get("target") == "local" else 1))
    for item in ordered:
        env_id = item.get("environmentId")
        if item.get("reachable") and isinstance(env_id, str) and env_id:
            if env_id in seen_env_ids:
                continue
            seen_env_ids.add(env_id)
        deduped.append(item)
    return deduped


def estimate_host_eligibility(
    host: dict[str, Any],
    *,
    weight: int,
    required_instance_id: str | None,
) -> dict[str, Any]:
    """Estimate T3 load-balancing eligibility for a host (explicitly non-exact)."""
    if not host.get("reachable"):
        return {"estimated": True, "status": "unknown", "reason": "host unreachable", "score": None, "weight": weight}
    if weight <= 0:
        return {"estimated": True, "status": "ineligible", "reason": "weight=0 (manual only)", "score": 0.0, "weight": weight}

    providers = host.get("providers") or {}
    if required_instance_id:
        entry = providers.get(required_instance_id)
        if not isinstance(entry, dict) or not entry.get("enabled"):
            return {
                "estimated": True,
                "status": "ineligible",
                "reason": f"default provider {required_instance_id!r} missing or disabled",
                "score": 0.0,
                "weight": weight,
            }

    res = host.get("resources") or {}
    cpu_count = res.get("cpuCount")
    cpu_util = res.get("cpuUtilization")
    mem_total = res.get("totalMemoryBytes")
    mem_avail = res.get("availableMemoryBytes")
    if (
        not isinstance(cpu_count, int)
        or cpu_count <= 0
        or cpu_util is None
        or not isinstance(mem_total, int)
        or mem_total <= 0
        or not isinstance(mem_avail, int)
        or mem_avail < 0
    ):
        return {"estimated": True, "status": "unknown", "reason": "incomplete CPU/RAM telemetry", "score": None, "weight": weight}
    if cpu_util >= 0.95:
        return {"estimated": True, "status": "ineligible", "reason": "cpu >= 95%", "score": 0.0, "weight": weight}
    mem_ratio = mem_avail / float(mem_total)
    if mem_ratio <= 0.05:
        return {"estimated": True, "status": "ineligible", "reason": "available memory <= 5%", "score": 0.0, "weight": weight}
    score = round(weight * cpu_count * (1.0 - float(cpu_util)) * mem_ratio, 1)
    return {"estimated": True, "status": "eligible", "reason": "estimated from local weights + live CPU/RAM", "score": score, "weight": weight}


def _repo_matches_exclude(canonical: str, title: str, excludes: set[str]) -> bool:
    if not excludes:
        return False
    slug = canonical.rsplit("/", 1)[-1].lower()
    owner_repo = "/".join(canonical.split("/")[-2:]).lower()
    return (
        canonical.lower() in excludes
        or owner_repo in excludes
        or slug in excludes
        or title.strip().lower() in excludes
    )


def _cell_for_host(repo: str, host: dict[str, Any]) -> dict[str, Any]:
    if not host.get("reachable") or host.get("dbStatus") != "ok":
        return {"status": "unknown", "detail": host.get("error") or host.get("dbError") or "unavailable"}

    registered_matches = [
        p for p in (host.get("projects") or [])
        if not p.get("isScratch") and (p.get("git") or {}).get("canonicalRepo") == repo
    ]
    if registered_matches:
        # Prefer a healthy registration if duplicate registrations exist.
        for proj in registered_matches:
            git_info = proj.get("git") or {}
            if git_info.get("exists") and not git_info.get("pushDisabled"):
                return {"status": "registered", "path": proj.get("workspaceRoot"), "projectId": proj.get("projectId")}
        proj = registered_matches[0]
        git_info = proj.get("git") or {}
        if not git_info.get("exists"):
            return {"status": "workspace missing", "path": proj.get("workspaceRoot"), "projectId": proj.get("projectId")}
        if git_info.get("pushDisabled"):
            return {"status": "push disabled", "path": proj.get("workspaceRoot"), "projectId": proj.get("projectId")}
        return {"status": "registered", "path": proj.get("workspaceRoot"), "projectId": proj.get("projectId")}

    unreg_matches = [
        c for c in (host.get("unregisteredCheckouts") or [])
        if (c.get("git") or {}).get("canonicalRepo") == repo
    ]
    if unreg_matches:
        chk = unreg_matches[0]
        git_info = chk.get("git") or {}
        return {
            "status": "checkout only",
            "path": chk.get("path"),
            "pushDisabled": bool(git_info.get("pushDisabled")),
        }

    return {"status": "missing"}


def _clone_url_for_repo(repo: str, observed_fetch: str | None) -> str:
    if observed_fetch and "://" not in observed_fetch and "@" in observed_fetch:
        return observed_fetch
    parts = repo.split("/", 1)
    if len(parts) == 2 and parts[0] == "github.com":
        return f"git@github.com:{parts[1]}.git"
    return observed_fetch or f"https://{repo}.git"


def _suggest_destination(host: dict[str, Any], repo: str, existing_path: str | None) -> str:
    home = host.get("home") or "~"
    slug = repo.rsplit("/", 1)[-1]
    base = f"{home}/code/{slug}"
    if existing_path and os.path.normpath(existing_path) == os.path.normpath(base):
        return f"{home}/code/{slug}-t3"
    return base


def build_audit_report(
    host_results: list[dict[str, Any]],
    *,
    days: int = DEFAULT_DAYS,
    min_threads: int = 1,
    excludes: set[str] | None = None,
) -> dict[str, Any]:
    """Build the full fleet audit report from collected host probes."""
    exclude_set = excludes or set()
    hosts = _dedupe_hosts(host_results)

    local_host = next((h for h in hosts if h.get("target") == "local" and h.get("reachable")), None)
    lb_cfg = (local_host or {}).get("loadBalancing") or {}
    lb_enabled = bool(lb_cfg.get("enabled", False))
    lb_weights: dict[str, int] = {
        str(k): int(v)
        for k, v in (lb_cfg.get("weights") or {}).items()
        if isinstance(v, (int, float))
    }
    default_sel = (local_host or {}).get("defaultModelSelection") or {}
    required_instance = default_sel.get("instanceId") if isinstance(default_sel, dict) else None

    host_summaries: list[dict[str, Any]] = []
    for host in hosts:
        env_id = host.get("environmentId")
        weight = lb_weights.get(env_id, 50) if isinstance(env_id, str) else 50
        eligibility = estimate_host_eligibility(host, weight=weight, required_instance_id=required_instance)
        res = host.get("resources") or {}
        host_summaries.append({
            "target": host.get("target"),
            "label": host.get("label") or host.get("target"),
            "environmentId": env_id,
            "reachable": bool(host.get("reachable")),
            "error": host.get("error"),
            "dbStatus": host.get("dbStatus", "unknown"),
            "dbError": host.get("dbError"),
            "os": host.get("os"),
            "arch": host.get("arch"),
            "serverVersion": host.get("serverVersion"),
            "resources": res,
            "keeper": host.get("keeper") or {"connected": False, "host": None, "isKeeper": False},
            "estimatedEligibility": eligibility,
        })

    # Aggregate repo activity across ALL reachable hosts with healthy DBs.
    repos: dict[str, dict[str, Any]] = {}
    for host in hosts:
        if not host.get("reachable") or host.get("dbStatus") != "ok":
            continue
        for proj in host.get("projects") or []:
            if proj.get("isScratch"):
                continue
            git_info = proj.get("git") or {}
            repo = git_info.get("canonicalRepo")
            if not repo:
                continue
            act = proj.get("activity") or {}
            entry = repos.setdefault(repo, {
                "repo": repo,
                "title": proj.get("title") or repo.rsplit("/", 1)[-1],
                "totalThreads": 0,
                "topLevelThreads": 0,
                "lastActive": None,
                "fetchUrl": git_info.get("fetchUrl") or "",
            })
            entry["totalThreads"] += int(act.get("totalThreads", 0))
            entry["topLevelThreads"] += int(act.get("topLevelThreads", 0))
            last_act = act.get("lastActive")
            if last_act and (entry["lastActive"] is None or last_act > entry["lastActive"]):
                entry["lastActive"] = last_act
            if not entry["fetchUrl"] and git_info.get("fetchUrl"):
                entry["fetchUrl"] = git_info["fetchUrl"]

    ranked = [
        r for r in repos.values()
        if r["totalThreads"] >= min_threads and not _repo_matches_exclude(r["repo"], r["title"], exclude_set)
    ]
    ranked.sort(key=lambda r: (-r["topLevelThreads"], -r["totalThreads"], r["repo"]))

    matrix: list[dict[str, Any]] = []
    remediation: list[dict[str, Any]] = []

    for repo_row in ranked:
        repo_key = repo_row["repo"]
        cells: dict[str, dict[str, Any]] = {}
        for host, summary in zip(hosts, host_summaries):
            host_key = str(summary["target"])
            cell = _cell_for_host(repo_key, host)
            cells[host_key] = cell

            if not summary["reachable"] or summary["dbStatus"] != "ok":
                continue
            weight = summary["estimatedEligibility"]["weight"]
            if weight <= 0:
                continue
            disk_free = (summary.get("resources") or {}).get("diskFreeBytes")
            low_disk = isinstance(disk_free, int) and disk_free < LOW_DISK_BYTES

            if cell["status"] == "missing":
                remediation.append({
                    "action": "clone_and_register",
                    "host": host_key,
                    "label": summary["label"],
                    "environmentId": summary["environmentId"],
                    "repo": repo_key,
                    "title": repo_row["title"],
                    "cloneUrl": _clone_url_for_repo(repo_key, repo_row.get("fetchUrl")),
                    "destinationPath": _suggest_destination(host, repo_key, None),
                    "lowDisk": low_disk,
                    "reason": "active repo missing from T3 on this host",
                })
            elif cell["status"] == "checkout only":
                if cell.get("pushDisabled"):
                    remediation.append({
                        "action": "clone_and_register",
                        "host": host_key,
                        "label": summary["label"],
                        "environmentId": summary["environmentId"],
                        "repo": repo_key,
                        "title": repo_row["title"],
                        "cloneUrl": _clone_url_for_repo(repo_key, repo_row.get("fetchUrl")),
                        "destinationPath": _suggest_destination(host, repo_key, cell.get("path")),
                        "lowDisk": low_disk,
                        "reason": (
                            f"unregistered checkout at {cell.get('path')} has push disabled; "
                            "leave it untouched and clone a clean checkout"
                        ),
                    })
                else:
                    remediation.append({
                        "action": "register_existing",
                        "host": host_key,
                        "label": summary["label"],
                        "environmentId": summary["environmentId"],
                        "repo": repo_key,
                        "title": repo_row["title"],
                        "workspaceRoot": cell.get("path"),
                        "lowDisk": low_disk,
                        "reason": "existing checkout found on disk; verify origin and register via t3_project_create",
                    })
            elif cell["status"] == "push disabled":
                remediation.append({
                    "action": "review_push_disabled",
                    "host": host_key,
                    "label": summary["label"],
                    "environmentId": summary["environmentId"],
                    "repo": repo_key,
                    "title": repo_row["title"],
                    "workspaceRoot": cell.get("path"),
                    "reason": "registered T3 checkout has push disabled; do not auto-modify remote",
                })
            elif cell["status"] == "workspace missing":
                remediation.append({
                    "action": "repair_missing_workspace",
                    "host": host_key,
                    "label": summary["label"],
                    "environmentId": summary["environmentId"],
                    "repo": repo_key,
                    "title": repo_row["title"],
                    "workspaceRoot": cell.get("path"),
                    "reason": "registered workspace path no longer exists on disk",
                })

        matrix.append({
            "repo": repo_key,
            "title": repo_row["title"],
            "totalThreads": repo_row["totalThreads"],
            "topLevelThreads": repo_row["topLevelThreads"],
            "lastActive": repo_row["lastActive"],
            "cells": cells,
        })

    findings: list[str] = []
    versions = {s["serverVersion"] for s in host_summaries if s["reachable"] and s.get("serverVersion")}
    if len(versions) > 1:
        findings.append(f"T3 server version skew across hosts: {', '.join(sorted(versions))}")
    if local_host is not None and not lb_enabled:
        findings.append("T3 loadBalancingEnabled is off in local client-settings.json")
    for s in host_summaries:
        if not s["reachable"]:
            findings.append(f"{s['target']}: unreachable ({s['error']}) - reported as unknown")
            continue
        if s["dbStatus"] != "ok":
            findings.append(f"{s['target']}: T3 database unreadable ({s['dbError']}) - reported as unknown")
        keeper_info = s["keeper"]
        if not keeper_info.get("connected") and not keeper_info.get("isKeeper"):
            findings.append(f"{s['target']}: ccswap keeper not connected")
        res = s.get("resources") or {}
        disk_free = res.get("diskFreeBytes")
        if isinstance(disk_free, int) and disk_free < LOW_DISK_BYTES:
            findings.append(f"{s['target']}: low free disk ({disk_free / 1024**3:.1f} GB < 50 GB)")
        mem_total = res.get("totalMemoryBytes")
        mem_avail = res.get("availableMemoryBytes")
        if isinstance(mem_total, int) and mem_total > 0 and isinstance(mem_avail, int):
            if mem_avail / float(mem_total) < LOW_MEM_RATIO:
                findings.append(
                    f"{s['target']}: low available memory ({mem_avail / 1024**3:.1f} / {mem_total / 1024**3:.1f} GB)"
                )
        elig = s["estimatedEligibility"]
        if elig["status"] == "ineligible" and elig["weight"] > 0:
            findings.append(f"{s['target']}: estimated ineligible ({elig['reason']})")

    return {
        "schemaVersion": 1,
        "generatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "days": days,
        "minThreads": min_threads,
        "loadBalancing": {
            "enabled": lb_enabled,
            "weights": lb_weights,
            "defaultProviderInstance": required_instance,
            "note": "Eligibility scores are estimated from local client-settings.json and SSH resource snapshots.",
        },
        "hosts": host_summaries,
        "repos": matrix,
        "findings": findings,
        "remediation": remediation,
    }


def run_fleet_audit(
    hosts: list[str] | None = None,
    *,
    days: int = DEFAULT_DAYS,
    min_threads: int = 1,
    excludes: list[str] | None = None,
    code_roots: tuple[str, ...] = DEFAULT_CODE_ROOTS,
    timeout: int = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    targets = parse_host_list(hosts)
    exclude_set = parse_exclude_set(excludes)
    with ThreadPoolExecutor(max_workers=max(1, len(targets))) as pool:
        results = list(
            pool.map(
                lambda target: probe_host(target, days=days, code_roots=code_roots, timeout=timeout),
                targets,
            )
        )
    return build_audit_report(results, days=days, min_threads=min_threads, excludes=exclude_set)


def _format_cell(cell: dict[str, Any]) -> str:
    status = cell.get("status", "unknown")
    if status == "checkout only" and cell.get("pushDisabled"):
        return "checkout [no-push]"
    return status


def format_audit_report(report: dict[str, Any]) -> str:
    lines: list[str] = []
    lb = report.get("loadBalancing") or {}
    lb_state = "enabled" if lb.get("enabled") else "disabled"
    lines.append(f"T3 Fleet Audit (last {report.get('days')}d, load balancing: {lb_state})")
    lines.append("")

    # Hosts table
    lines.append("Hosts (eligibility is estimated from local weights + live CPU/RAM):")
    for h in report.get("hosts") or []:
        target = h["target"]
        label = h["label"]
        title = target if label == target else f"{target} ({label})"
        if not h["reachable"]:
            lines.append(f"  {title}: UNKNOWN (unreachable: {h['error']})")
            continue
        res = h.get("resources") or {}
        cpus = res.get("cpuCount") or "?"
        cpu_pct = f"{res['cpuUtilization'] * 100:.0f}%" if res.get("cpuUtilization") is not None else "?"
        mem_a = f"{res['availableMemoryBytes'] / 1024**3:.1f}" if isinstance(res.get("availableMemoryBytes"), int) else "?"
        mem_t = f"{res['totalMemoryBytes'] / 1024**3:.1f}" if isinstance(res.get("totalMemoryBytes"), int) else "?"
        disk = f"{res['diskFreeBytes'] / 1024**3:.0f}GB" if isinstance(res.get("diskFreeBytes"), int) else "?"
        elig = h["estimatedEligibility"]
        score_txt = f"est={elig['score']}" if elig.get("score") is not None else f"est={elig['status']}"
        keeper_txt = "keeper:ok" if (h["keeper"].get("connected") or h["keeper"].get("isKeeper")) else "keeper:none"
        ver = h.get("serverVersion") or "unknown"
        lines.append(
            f"  {title}: {cpus}c {cpu_pct} cpu, {mem_a}/{mem_t}GB free, {disk} disk, "
            f"w={elig['weight']}, {score_txt}, {keeper_txt}, t3={ver}"
        )

    repos = report.get("repos") or []
    host_keys = [h["target"] for h in (report.get("hosts") or [])]
    lines.append("")
    if not repos:
        lines.append("Active repositories: none found in window.")
    else:
        lines.append("Active repositories (ranked by aggregated thread activity):")
        repo_w = max(12, *(len(r["repo"]) for r in repos))
        col_w = {hk: max(len(hk), 10, *(len(_format_cell(r["cells"].get(hk, {}))) for r in repos)) for hk in host_keys}
        header = f"  {'repo'.ljust(repo_w)}  {'threads'.rjust(9)}  " + "  ".join(hk.ljust(col_w[hk]) for hk in host_keys)
        lines.append(header.rstrip())
        for r in repos:
            t_str = f"{r['topLevelThreads']}/{r['totalThreads']}"
            row = f"  {r['repo'].ljust(repo_w)}  {t_str.rjust(9)}  " + "  ".join(
                _format_cell(r["cells"].get(hk, {})).ljust(col_w[hk]) for hk in host_keys
            )
            lines.append(row.rstrip())

    findings = report.get("findings") or []
    if findings:
        lines.append("")
        lines.append("Findings:")
        for item in findings:
            lines.append(f"  - {item}")

    remediation = report.get("remediation") or []
    if remediation:
        lines.append("")
        lines.append("Remediation plan (read-only; execute via T3 t3_project_clone / t3_project_create):")
        for item in remediation:
            action = item["action"]
            if action == "clone_and_register":
                disk_note = " [LOW DISK - skip auto-clone]" if item.get("lowDisk") else ""
                lines.append(
                    f"  - {item['host']}: clone {item['repo']} -> {item['destinationPath']} "
                    f"and register as {item['title']!r}{disk_note} ({item['reason']})"
                )
            elif action == "register_existing":
                lines.append(
                    f"  - {item['host']}: register existing {item['workspaceRoot']} as {item['title']!r} ({item['reason']})"
                )
            else:
                lines.append(f"  - {item['host']}: {action} {item['repo']} at {item.get('workspaceRoot')} ({item['reason']})")

    return "\n".join(lines)
