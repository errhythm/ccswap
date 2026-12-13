"""Measure bounded Codex launches without recording transcripts."""

import argparse
import json
import os
import re
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor

from ccswap import codex_gate
from ccswap.codex_binary import resolve_codex_binary
from ccswap.codex_session import child_env
from ccswap.exceptions import SessionError
from ccswap.settings import load_settings


def _probe(command: list[str], requested: dict[str, str], env: dict[str, str]) -> dict:
    with tempfile.TemporaryDirectory() as cwd:
        proc = subprocess.run(
            command,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=90,
            check=False,
        )
    if proc.returncode or proc.stdout.strip() != "OK":
        return {"status": "failed", "exit": proc.returncode}
    reported = {}
    for key, label in (("model", "model"), ("effort", "reasoning effort")):
        match = re.search(rf"^{label}:[ \t]*(\S+)", proc.stderr, re.MULTILINE)
        if not match:
            return {"status": "unverified"}
        reported[key] = match[1]
    return {"status": "ok" if reported == requested else "drift", "reported": reported}


def _timed_probe(
    command: list[str], requested: dict[str, str], env: dict[str, str]
) -> dict:
    started = time.monotonic()
    try:
        result = _probe(command, requested, env)
    except subprocess.TimeoutExpired:
        result = {"status": "timeout"}
    except OSError:
        result = {"status": "unavailable"}
    return {**result, "seconds": round(time.monotonic() - started, 3)}


def run(switcher, args: argparse.Namespace) -> int:
    requested = {"model": args.model, "effort": args.effort}
    settings = load_settings(switcher.backup_dir)
    env, _ = child_env(dict(os.environ), switcher.codex_home)
    results = []
    code = 0
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=args.parallel) as pool:
        while len(results) < args.runs:
            decision = codex_gate.check(switcher, settings)
            if not decision.allowed:
                code = decision.code
                break
            resolving = time.monotonic()
            try:
                prefix = resolve_codex_binary(env)
            except SessionError:
                results.append(
                    {
                        "status": "unavailable",
                        "seconds": round(time.monotonic() - resolving, 3),
                    }
                )
                code = 1
                break
            command = [
                *prefix,
                "exec",
                "--ephemeral",
                "--sandbox",
                "read-only",
                "--skip-git-repo-check",
                "--ignore-user-config",
                "--model",
                args.model,
                "-c",
                f'model_reasoning_effort="{args.effort}"',
                "Reply with only OK. Do not use tools.",
            ]
            count = min(args.parallel, args.runs - len(results))
            batch = [
                pool.submit(_timed_probe, command, requested, env) for _ in range(count)
            ]
            results.extend(job.result() for job in batch)
            if any(result["status"] != "ok" for result in results):
                code = 1
                break
    elapsed = time.monotonic() - started
    passed = sum(row["status"] == "ok" for row in results)
    print(
        json.dumps(
            {
                "requested": requested,
                "runs": args.runs,
                "parallel": args.parallel,
                "results": results,
                "passed": passed,
                "exit": code,
                "seconds": round(elapsed, 3),
                "successesPerMinute": round(60 * passed / elapsed, 3) if elapsed else 0,
            }
        )
    )
    return code
