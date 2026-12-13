"""Model and reasoning preferences shared by opt-in Codex launchers."""

import argparse
import json
import re
from pathlib import Path

from ccswap import paths
from ccswap.exceptions import LockError, MigrationError
from ccswap.fsutil import atomic_write_text
from ccswap.locking import FileLock

EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max", "ultra")


def add_parser(commands) -> None:
    parser = commands.add_parser(
        "model", help="Manage model preferences for Codex launchers"
    )
    actions = parser.add_subparsers(dest="operation", required=True)
    actions.add_parser("list", help="Show saved preferences as JSON")
    get = actions.add_parser("get", help="Resolve a workload or fall back to default")
    get.add_argument("workload", nargs="?", default="default")
    get.add_argument(
        "--plain", action="store_true", help="Print MODEL EFFORT instead of JSON"
    )
    save = actions.add_parser("set", help="Save a workload or default")
    save.add_argument("workload")
    save.add_argument("model")
    save.add_argument("effort", choices=EFFORTS)
    actions.add_parser("unset", help="Remove a saved preference").add_argument(
        "workload"
    )


def _validate_name(name: str) -> None:
    if not re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", name):
        raise ValueError("Use a lowercase workload name of up to 64 characters")


def _validate_entry(entry: object) -> None:
    if not isinstance(entry, dict) or set(entry) != {"model", "effort"}:
        raise ValueError("Expected a model and effort")
    if not isinstance(entry["model"], str) or not re.fullmatch(
        r"[a-zA-Z0-9][a-zA-Z0-9._/-]*", entry["model"]
    ):
        raise ValueError("Invalid model ID")
    if entry["effort"] not in EFFORTS:
        raise ValueError("Invalid reasoning effort")


def _load(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise TypeError("Expected a workload map")
    for name, entry in data.items():
        _validate_name(name)
        _validate_entry(entry)
    return data


def execute(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    path = paths.get_backup_root() / "codex-models.json"
    try:
        if args.operation != "list":
            _validate_name(args.workload)
        if args.operation == "set":
            entry = {"model": args.model, "effort": args.effort}
            _validate_entry(entry)
        if args.operation in ("set", "unset"):
            # Even the lock file makes an empty target look like an existing backup.
            paths.migrate_legacy_backup_dir(path.parent)
            with FileLock(path.with_suffix(".lock")):
                data = _load(path)
                if args.operation == "set":
                    data[args.workload] = entry
                elif args.workload in data:
                    del data[args.workload]
                else:
                    raise ValueError("No such saved preference")
                atomic_write_text(
                    path, json.dumps(data, indent=2, sort_keys=True) + "\n"
                )
        else:
            data = _load(path)
        if args.operation == "get":
            source = args.workload if args.workload in data else "default"
            if source not in data:
                raise ValueError("No matching workload or default")
            entry = data[source]
            if args.plain:
                print(entry["model"], entry["effort"])
                return
            data = dict(entry, source=source)
        print(json.dumps(data, sort_keys=True))
    except (ValueError, TypeError, OSError, LockError, MigrationError) as exc:
        parser.error(str(exc))
