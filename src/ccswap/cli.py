"""Command-line interface for Claude Swap."""

from __future__ import annotations

import argparse
import contextlib
import contextvars
import json
import logging
import math
import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import NoReturn

import ccswap
from ccswap import paths, printer
from ccswap.codex import CodexAccountSwitcher
from ccswap.exceptions import ClaudeSwitchError, ConfigError, LockError
from ccswap.json_output import error_envelope
from ccswap.printer import (
    accent,
    bolded,
    dimmed,
    error,
    force_utf8_output,
    muted,
    warning,
)
from ccswap.quota_display import QuotaDirection, quota_display_override
from ccswap.settings import load_ui_settings, load_update_settings
from ccswap.switcher import ClaudeAccountSwitcher


def _prog_name() -> str:
    """The command name to show in usage/help.

    argparse otherwise defaults to ``os.path.basename(sys.argv[0])``, which for
    an installed entry-point shim renders as an ugly absolute path (e.g.
    ``python.exe C:\\Users\\me\\.local\\bin\\cswap``). We strip that down to the
    bare command the user typed (``ccswap`` / ``cswap``), falling back to
    ``ccswap`` for ``python -m ccswap`` and odd launchers.
    """
    name = os.path.basename(sys.argv[0] or "")
    for ext in (".exe", ".pyw", ".py"):
        if name.lower().endswith(ext):
            name = name[: -len(ext)]
            break
    if not name or name in {"__main__", "python", "python3", "py"}:
        return "ccswap"
    return name


# Memorable subcommand aliases → the long-standing flags they expand to. Lets
# users type `cswap list`, `cswap status`, `ccswap add`, etc. instead of `--list`
# / `--status` / `--add-account`, which all still work. `switch` is special-cased
# below (a bare `switch` rotates; `switch <target>` jumps to one account) and
# `run`/`auto` keep their own pre-dispatch parsers, so none of those are listed here.
_SUBCOMMAND_FLAGS = {
    "help": "--help",
    "list": "--list",
    "ls": "--list",
    "status": "--status",
    "add": "--add-account",
    "add-token": "--add-token",
    "remove": "--remove-account",
    "rm": "--remove-account",
    "disable": "--disable-account",
    "enable": "--enable-account",
    "relogin": "--relogin-account",
    "login": "--login",
    "export": "--export",
    "import": "--import",
    "import-usage": "--import-usage",
    "purge": "--purge",
    "upgrade": "--upgrade",
    "update": "--upgrade",
    "tui": "--tui",
    "watch": "--watch",
    "menubar": "--menubar",
}


def _translate_subcommand(argv: list[str]) -> list[str]:
    """Rewrite a leading memorable subcommand into the equivalent flag argv.

    ``argv`` is the args after the program name. The rewrite only fires when the
    first token is a recognized verb (which never starts with '-'), so the
    established ``--flag`` interface — and every existing test that drives it —
    is left untouched. Tokens after the verb pass through verbatim, so flags
    like ``--json``, ``--strategy``, ``--slot``, and ``--force`` keep combining
    exactly as before (e.g. ``ccswap switch --strategy best``, ``cswap list --json``).
    """
    if not argv:
        return argv

    verb, rest = argv[0], argv[1:]

    if verb == "switch":
        # Bare `switch` rotates; `switch <num|email>` jumps to that account.
        if rest and not rest[0].startswith("-"):
            return ["--switch-to", *rest]
        return ["--switch", *rest]

    flag = _SUBCOMMAND_FLAGS.get(verb)
    if flag is not None:
        return [flag, *rest]

    return argv


def _run_command(argv: list[str]) -> None:
    """Handle `cswap run NUM|EMAIL [--no-share] [-- <claude args>]`.

    Pre-dispatched before the main parser is built: a positional subcommand
    can't coexist with main()'s mutually-exclusive flag group, and this keeps
    the existing parser untouched. Limitation: `run` must be the
    first argument (`cswap --debug run 2` is not supported; use
    `cswap run 2 --debug`).

    On POSIX this execs claude and never returns; on Windows it exits with
    claude's return code. Either way the post-dispatch update check in
    main() is unreachable, which is intended.
    """
    # Everything after the first `--` is forwarded to claude verbatim.
    if "--" in argv:
        split = argv.index("--")
        head, tail = argv[:split], argv[split + 1 :]
    else:
        head, tail = argv, []

    parser = argparse.ArgumentParser(
        prog=f"{_prog_name()} run",
        description=(
            "[EXPERIMENTAL] Launch Claude Code as a stored account in this "
            "terminal only (the default login and other terminals are "
            "unaffected)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  ccswap run 2
  ccswap run user@example.com
  ccswap run 2 --no-share
  ccswap run 2 --share-history
  ccswap run 2 --require-session
  ccswap run 2 -- --resume
        """,
    )
    parser.add_argument(
        "account",
        nargs="?",
        metavar="NUM|EMAIL",
        help="Account to run (number or email). Omit to use the current "
        "directory's mapping (see `ccswap map`).",
    )
    _add_session_options(parser)
    args = parser.parse_args(head)

    # The parser's --help belongs on stdout. Nothing printed after it does:
    # see _run_launch.
    protocol_stdout = sys.stdout
    with contextlib.redirect_stdout(sys.stderr):
        _run_launch(args, tail, protocol_stdout=protocol_stdout)


def _add_session_options(parser: argparse.ArgumentParser) -> None:
    """Add the options `ccswap run` and `ccswap rc` share."""
    parser.add_argument(
        "--no-share",
        action="store_true",
        help=(
            "Don't share settings/keybindings/CLAUDE.md/skills/commands/agents/rules "
            "from ~/.claude into the session profile (and remove previously "
            "shared items). Chat history is not affected: see "
            "--no-share-history"
        ),
    )
    parser.add_argument(
        "--share-history",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Share conversation history (projects/ and history.jsonl) from "
            "~/.claude into the session profile, so every account sees one "
            "unified history. History the profile already accumulated is "
            "merged into ~/.claude first. --no-share-history restores "
            "per-account history (the default, unless `ccswap config set "
            "run.shareHistory true`). On Windows, projects/ is shared either "
            "way and history.jsonl only when symlinks are allowed (Developer "
            "Mode, or an elevated terminal)."
        ),
    )
    parser.add_argument(
        "--require-session",
        action="store_true",
        help=(
            "Refuse to launch when the account is already the active default "
            "login, instead of running plain claude on that login (which a "
            "later switch could pull out from under the session)"
        ),
    )
    parser.add_argument(
        "--auto-pick",
        action="store_true",
        help=(
            "Pick the least-busy account with headroom under the autoswitch "
            "threshold, ignoring directory mappings (overrides run.autoPick)"
        ),
    )
    parser.add_argument(
        "--fail-closed",
        action="store_true",
        help=(
            "Exit with status 3 instead of falling back to the default login "
            "when no account has room (overrides run.failClosed)"
        ),
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Hide informational notices on stderr; warnings and errors still print",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable debug logging",
    )


_RC_DESCRIPTION = """\
[EXPERIMENTAL] Start Claude Code Remote Control as a stored account: short
for `ccswap run NUM|EMAIL -- remote-control`, with the launch rules of
`ccswap run`. `rc` and `remote-control` are one command.

  NUM|EMAIL   Account (number or email). Omit to use the current directory's
              mapping (see `ccswap map`).
  NAME        Session name, as claude.ai/code shows it. A single argument is
              always the account: with the mapping, use -n.

An option not listed below goes to `claude remote-control` as typed, with the
arguments after it, so the account and the name come first. `--debug` is
ccswap's own: claude's is `-d`, or goes after `--`.

Examples:
  ccswap rc 2 laptop
  ccswap rc -n laptop -w -c
  ccswap rc 2 --capacity 4
"""


def _rc_command(verb: str, argv: list[str]) -> None:
    """Handle `ccswap rc [NUM|EMAIL] [NAME] [options] [-- <claude args>]`.

    `ccswap run` with ``remote-control`` in front of the forwarded arguments,
    under either spelling (``verb``). No positional and no abbreviation in
    the parser, on purpose: what it does not know is forwarded to claude, and
    a positional would take the value of a claude option (``--spawn
    worktree``) for the account or the name.
    """
    split = argv.index("--") if "--" in argv else len(argv)
    parser = argparse.ArgumentParser(
        prog=f"{_prog_name()} {verb}",
        usage="%(prog)s [NUM|EMAIL] [NAME] [options] [claude options] [-- claude args]",
        description=_RC_DESCRIPTION,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    parser.add_argument("-n", "--name", metavar="NAME", help="Same as NAME")
    parser.add_argument(
        "-c", "--continue", dest="continue_last", action="store_true",
        help="Reattach to the session last recorded for this directory",
    )
    parser.add_argument(
        "-w", "--worktree", action="store_true",
        help="A git worktree per session started on demand (`--spawn worktree`)",
    )
    _add_session_options(parser)
    args, rest = parser.parse_known_args(argv[:split])

    # In front of the first forwarded option: the account, then the name.
    first_option = next(
        (index for index, arg in enumerate(rest) if arg.startswith("-")), len(rest)
    )
    positionals, forwarded = rest[:first_option], rest[first_option:]
    if len(positionals) > 2:
        parser.error(f"unexpected argument: {positionals[2]}")
    if len(positionals) == 2 and args.name is not None:
        parser.error("the name is given twice: as NAME and with -n/--name")
    args.account = positionals[0] if positionals else None
    name = positionals[1] if len(positionals) == 2 else args.name

    claude_args = ["remote-control"]
    if name is not None:
        claude_args += ["--name", name]
    if args.continue_last:
        claude_args.append("--continue")
    if args.worktree:
        claude_args += ["--spawn", "worktree"]
    # Stdout is claude's here as well: see _run_launch.
    protocol_stdout = sys.stdout
    with contextlib.redirect_stdout(sys.stderr):
        _run_launch(
            args,
            [*claude_args, *forwarded, *argv[split + 1 :]],
            protocol_stdout=protocol_stdout,
        )


def _run_launch(
    args: argparse.Namespace,
    tail: list[str],
    *,
    protocol_stdout=None,
) -> None:
    """Resolve the account for `cswap run` and hand the terminal to claude.

    Runs with stdout redirected to stderr. Stdout belongs to claude, and a
    caller may be reading it as data (`cswap run 2 -- -p ... --output-format
    stream-json`), so a notice printed there lands in that stream: ahead of
    claude's output when stdout is unbuffered, after it on Windows, where
    cswap stays resident and flushes its buffer at exit. On a POSIX pipe it
    is lost instead, because the exec discards what is still buffered.

    The redirect covers every print on the way to the launch, the session
    bootstrap's included, and rebinds only Python's ``sys.stdout``: claude
    inherits the real stream.
    """
    try:
        switcher = ClaudeAccountSwitcher(debug=args.debug)
        _guard_root(switcher)

        from ccswap.session import SessionManager, auto_pick_slot, describe_fail_closed_block
        from ccswap.settings import load_run_settings

        manager = SessionManager(switcher)
        run_cfg = load_run_settings(switcher.backup_dir)
        fail_closed = args.fail_closed or run_cfg.fail_closed
        want_auto_pick = args.auto_pick or run_cfg.auto_pick or fail_closed

        # Pure metadata invocations (`--version`, `--help`) never consume quota
        # and must keep working even when all accounts are exhausted.
        if tail in (["--version"], ["-v"], ["--help"], ["-h"]):
            manager.exec_default(tail)
            return  # only reachable in tests

        if args.account is not None:
            _refuse_session_in_file_backend(switcher)
            manager.run(
                args.account,
                tail,
                share=not args.no_share,
                share_history=args.share_history,
                require_session=args.require_session,
                quiet=args.quiet,
            )
            return  # only reachable in tests where exec/exit is mocked

        # No account given: resolve from the current directory's mapping unless
        # --auto-pick was explicitly requested on the command line.
        # The mapping names an account; the slot is only where it sat a
        # moment ago, so the identity goes along and run refuses another one.
        slot, email, org_uuid = (
            (None, None, "") if args.auto_pick
            else switcher.account_for_directory(os.getcwd())
        )
        if slot is not None and email is not None:
            _refuse_session_in_file_backend(switcher)
            manager.run(
                slot,
                tail,
                share=not args.no_share,
                share_history=args.share_history,
                require_session=args.require_session,
                quiet=args.quiet,
                expected_identity=(email, org_uuid),
            )
            return  # only reachable in tests
        if email is not None:
            if fail_closed:
                error(
                    f"ccswap run: mapped account {email} no longer exists; "
                    "refusing to fall back to the default login (--fail-closed)."
                )
                sys.exit(3)
            warning(
                f"Mapped account {email} no longer exists — "
                "launching the default account."
            )
        elif want_auto_pick:
            try:
                picked = auto_pick_slot(
                    switcher,
                    args.require_session,
                    record_lease=True,
                    fail_closed=fail_closed,
                )
            except Exception as exc:  # a launch must not fail on the picker
                logging.getLogger(__name__).debug("auto-pick failed", exc_info=True)
                if fail_closed:
                    error(
                        f"ccswap run: could not pick an account ({exc}); "
                        "refusing to fall back to the default login (--fail-closed)."
                    )
                    sys.exit(3)
                if args.require_session:
                    raise ClaudeSwitchError(
                        f"--require-session: could not pick an account ({exc}); "
                        "refusing to run plain claude on the default login."
                    ) from exc
                if not args.quiet:
                    print(dimmed(f"ccswap run: could not pick an account ({exc}) — launching the default account."))
                manager.exec_default(tail)
                return  # only reachable in tests
            if picked is not None:
                num, pick_email, count, used = picked
                if not args.quiet:
                    mode = load_ui_settings(switcher.backup_dir).effective_quota_display
                    quota = mode.label(used) if used is not None else "usage unknown"
                    print(
                        dimmed(
                            f"ccswap run: picked account {num} ({pick_email}), "
                            f"{count} live session{'' if count == 1 else 's'}, {quota}"
                        )
                    )
                _refuse_session_in_file_backend(switcher)
                manager.run(
                    num,
                    tail,
                    share=not args.no_share,
                    share_history=args.share_history,
                    require_session=args.require_session,
                    quiet=args.quiet,
                )
                return  # only reachable in tests
            if fail_closed:
                from ccswap.stream_json import (
                    fail_closed_quota_summary,
                    is_claude_stream_json_invocation,
                    resumed_session_id,
                    serve_fail_closed_stream_json,
                )

                if is_claude_stream_json_invocation(tail):
                    try:
                        summary = fail_closed_quota_summary(
                            switcher, require_session=args.require_session
                        )
                    except Exception:
                        logging.getLogger(__name__).debug(
                            "stream-json fail-closed summary failed", exc_info=True
                        )
                        summary = None
                    if summary is not None:
                        sys.exit(
                            serve_fail_closed_stream_json(
                                summary,
                                session_id=resumed_session_id(tail),
                                stdout=protocol_stdout,
                            )
                        )
                try:
                    detail = describe_fail_closed_block(
                        switcher, require_session=args.require_session
                    )
                except Exception:
                    logging.getLogger(__name__).debug(
                        "fail-closed detail formatting failed", exc_info=True
                    )
                    detail = ""
                msg = (
                    "ccswap run: no account has room under the autoswitch "
                    "threshold; refusing to launch (--fail-closed)."
                )
                if detail:
                    msg = f"{msg} [{detail}]"
                error(msg)
                sys.exit(3)
            if args.require_session:
                raise ClaudeSwitchError(
                    "--require-session: no other account has room under the "
                    "autoswitch threshold; refusing to run plain claude on the "
                    "default login."
                )
            if not args.quiet:
                print(
                    dimmed(
                        "ccswap run: no account has room under the autoswitch "
                        "threshold — launching the default account."
                    )
                )
        else:
            if not args.quiet:
                print(
                    dimmed(
                        f"No account mapped for {os.getcwd()} — "
                        "launching the default account."
                    )
                )
        manager.exec_default(tail)
    except ClaudeSwitchError as e:
        error(f"Error: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        print(f"\n{dimmed('Operation cancelled')}")
        sys.exit(130)


def _refuse_session_in_file_backend(switcher: ClaudeAccountSwitcher) -> None:
    """Session profiles keep their credentials in the macOS Keychain, which the
    file backend promises never to touch, so refuse before starting one."""
    from ccswap.models import Platform

    if switcher.platform == Platform.MACOS and switcher.credential_backend == "file":
        raise ConfigError(
            "ccswap run (session mode) needs the macOS Keychain and is not "
            "supported with credentials.backend file. Use `ccswap switch` instead."
        )


def _guard_root(switcher: ClaudeAccountSwitcher) -> None:
    """Refuse to run as root outside a container (shared by run/map/unmap)."""
    if sys.platform != "win32":
        if os.geteuid() == 0 and not switcher._is_running_in_container():
            error("Error: Do not run this script as root (unless running in a container)")
            sys.exit(1)


def _person_at_terminal(args: argparse.Namespace) -> bool:
    """Whether a person is running this command and can answer a system prompt.

    The switcher's ``interactive`` flag: it lets the macOS Keychain migration
    wait for the permission window. False for ``--json`` (a program reads the
    result, even from a terminal) and for the menu bar app (launchd runs it),
    and otherwise true only when stdin and stderr are both terminals: stderr
    carries the notice that says what the window is for.
    """
    if args.json or args.menubar:
        return False
    try:
        return sys.stdin.isatty() and sys.stderr.isatty()
    except (AttributeError, ValueError):  # a closed or replaced stream
        return False


def _map_command(argv: list[str]) -> None:
    """Handle `cswap map [NUM|EMAIL[,NUM|EMAIL...]] [PATH]`.

    With no account, lists all mappings. Otherwise maps PATH (default: the
    current directory) to the given account(s), in fallback order. Pre-dispatched before the main
    parser for the same reason as `run` (the main parser's required
    mutually-exclusive group can't hold a positional subcommand).
    """
    parser = argparse.ArgumentParser(
        prog=f"{_prog_name()} map",
        description=(
            "Map a stored account to a directory so `ccswap run` (with no "
            "account) auto-launches it there. With no arguments, lists all "
            "mappings."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  ccswap map 2 ~/work/client-app
  ccswap map 4,1 ~/work/client-app     # prefer 4, fall back to 1 when it is at its limit
  ccswap map --add 3 ~/work/client-app # append a fallback to an existing mapping
  ccswap map user@example.com          # map the current directory
  ccswap map                           # list all mappings
        """,
    )
    parser.add_argument(
        "account",
        nargs="?",
        metavar="NUM|EMAIL[,...]",
        help="Account(s) to map, comma-separated in fallback order. Omit to list mappings.",
    )
    parser.add_argument(
        "path",
        nargs="?",
        metavar="PATH",
        help="Directory to map (default: current directory)",
    )
    parser.add_argument(
        "--add",
        action="store_true",
        help="Append the account(s) to the path's existing mapping instead of replacing it",
    )
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")
    args = parser.parse_args(argv)

    try:
        switcher = ClaudeAccountSwitcher(debug=args.debug)
        _guard_root(switcher)

        if args.account is None:
            switcher.list_mappings()
            return

        from ccswap.mappings import MappingStore, entry_accounts, normalize_path

        store = MappingStore(switcher.backup_dir)
        resolved = [
            switcher.resolve_account(a.strip()) for a in args.account.split(",")
        ]
        target = args.path or os.getcwd()
        if not os.path.isdir(target):
            warning(f"Warning: {target} is not an existing directory (mapping it anyway)")
        previous = store.get(target)
        prev_accounts = entry_accounts(previous) if previous else []
        new = [(e, o or "") for _, e, o in resolved]
        store.set_accounts(target, (prev_accounts if args.add else []) + new)

        shown = normalize_path(target)
        final = entry_accounts(store.get(target))
        nums = {(e, o or ""): n for n, e, o in resolved}
        label = ", ".join(
            f"Account-{nums[a]} ({a[0]})" if a in nums else a[0] for a in final
        )
        if previous and not args.add and prev_accounts != final:
            was = ", ".join(e for e, _ in prev_accounts)
            print(f"{accent('Mapped')} {shown} → {label} {muted(f'(was {was})')}")
        else:
            print(f"{accent('Mapped')} {shown} → {label}")
    except ClaudeSwitchError as e:
        error(f"Error: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        print(f"\n{dimmed('Operation cancelled')}")
        sys.exit(130)


def _unmap_command(argv: list[str]) -> None:
    """Handle `cswap unmap [PATH]` — remove a directory→account mapping."""
    parser = argparse.ArgumentParser(
        prog=f"{_prog_name()} unmap",
        description="Remove a directory → account mapping (default: current directory).",
    )
    parser.add_argument(
        "path",
        nargs="?",
        metavar="PATH",
        help="Directory to unmap (default: current directory)",
    )
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")
    args = parser.parse_args(argv)

    try:
        switcher = ClaudeAccountSwitcher(debug=args.debug)
        _guard_root(switcher)

        from ccswap.mappings import MappingStore, normalize_path

        store = MappingStore(switcher.backup_dir)
        target = args.path or os.getcwd()
        shown = normalize_path(target)
        if store.remove(target):
            print(f"{accent('Unmapped')} {shown}")
        else:
            print(dimmed(f"No mapping for {shown}"))
    except ClaudeSwitchError as e:
        error(f"Error: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        print(f"\n{dimmed('Operation cancelled')}")
        sys.exit(130)


def _unclaimed_command(argv: list[str]) -> None:
    """Handle `ccswap unclaimed [--purge ID]` — inspect or drop a stash row.

    The stash holds credential bytes a switch or a consume gate could not
    attribute to a slot. Rows normally clear themselves (the next gate pass
    adopts or retires them), but two states need a human: a row whose bytes
    are unreadable until a keychain is unlocked or a mode is fixed, and one
    whose metadata was lost, which no pass can ever adopt. ``--json`` lists
    only bare ids, so without this there is nothing to look at and nothing to
    drop short of hand-editing the manifest.
    """
    parser = argparse.ArgumentParser(
        prog=f"{_prog_name()} unclaimed",
        description=(
            "List stashed credential entries, or purge one by id. "
            "Purging deletes the bytes — recovery is /login + `ccswap add`."
        ),
    )
    parser.add_argument(
        "--purge",
        metavar="ID",
        help="Delete this entry's bytes and manifest row",
    )
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")
    args = parser.parse_args(argv)

    try:
        switcher = ClaudeAccountSwitcher(debug=args.debug)
        _guard_root(switcher)
        entries = switcher.list_unclaimed_credentials()

        if args.purge:
            if args.purge not in entries:
                error(f"Error: no unclaimed entry {args.purge}")
                sys.exit(1)
            switcher._store._remove_unclaimed_credential(args.purge)
            print(f"{accent('Purged')} {args.purge}")
            return

        if not entries:
            print(dimmed("No unclaimed credential entries"))
            return
        for entry_id, meta in sorted(entries.items()):
            slot = meta.get("configSlot") or "?"
            reason = meta.get("reason") or "orphaned (no manifest row)"
            print(f"{entry_id}  slot {slot}  {reason}")
    except ClaudeSwitchError as e:
        error(f"Error: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        print(f"\n{dimmed('Operation cancelled')}")
        sys.exit(130)


def _history_command(argv: list[str]) -> None:
    """Handle `ccswap history [--provider P] [--days N] [--json]`.

    Reads the local usage history rows only (no network, no credentials).
    """
    import time

    from ccswap import usage_history

    parser = argparse.ArgumentParser(
        prog=f"{_prog_name()} history",
        description=(
            "Show each account's weekly usage over time and when it would hit 100% "
            "at its average burn rate of the last N days."
        ),
    )
    parser.add_argument("--provider", choices=("claude", "codex", "agy", "all"), default="all")
    parser.add_argument("--days", type=int, default=7, metavar="N",
                        help="Look back this many days (default 7)")
    parser.add_argument("--json", action="store_true", help="Emit rows and projections as JSON")
    args = parser.parse_args(argv)
    if args.days < 1:
        parser.error("--days must be at least 1")

    now = time.time()
    rows = usage_history.read_rows(paths.get_backup_root(), args.provider, now - args.days * 86400)
    projections = usage_history.project(rows, now)
    if args.json:
        # Ids are hashes an email can be checked against; keep them out of pasteable output.
        for item in projections:
            del item["points"]
            item.pop("id", None)
        rows = [{k: v for k, v in row.items() if k != "id"} for row in rows]
        print(json.dumps({"schemaVersion": 1, "days": args.days, "rows": rows,
                          "projections": projections}, indent=2))
    else:
        mode = load_ui_settings(paths.get_backup_root()).effective_quota_display
        print(usage_history.render(projections, args.days, now, mode))


def _swap_command(argv: list[str]) -> None:
    """Handle `cswap swap NUM|EMAIL|ALIAS NUM|EMAIL|ALIAS`.

    Exchanges the two accounts' slot numbers (list order and numeric
    targets). Pre-dispatched before the main parser for the same reason as
    `alias` (the main parser's required mutually-exclusive group can't hold
    a positional subcommand).
    """
    parser = argparse.ArgumentParser(
        prog=f"{_prog_name()} swap",
        description=(
            "Exchange two accounts' slot numbers, so they trade places in "
            "`ccswap list` and as numeric targets. Aliases, backups, and "
            "session history move with their account."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  ccswap swap 1 2
  ccswap swap dev user@example.com
        """,
    )
    parser.add_argument("first", metavar="NUM|EMAIL|ALIAS", help="One account")
    parser.add_argument("second", metavar="NUM|EMAIL|ALIAS", help="The other account")
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")
    args = parser.parse_args(argv)

    try:
        switcher = ClaudeAccountSwitcher(debug=args.debug)
        _guard_root(switcher)
        num_a, num_b = switcher.swap_accounts(args.first, args.second)
        print(f"{accent('Swapped')} Account {num_a} and Account {num_b}:")
        data = switcher._get_sequence_data() or {}
        accounts = data.get("accounts", {})
        for num in sorted((num_a, num_b), key=int):
            email = accounts.get(num, {}).get("email", "")
            print(f"  {num}: {email}")
    except ClaudeSwitchError as e:
        error(f"Error: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        print(f"\n{dimmed('Operation cancelled')}")
        sys.exit(130)


def _move_command(argv: list[str]) -> None:
    """Handle `cswap move NUM|EMAIL|ALIAS SLOT`.

    Assigns an account to a specific slot number. If the slot is empty the
    account is relocated there (its old slot is freed); if it is occupied the
    two accounts trade places. `swap a b` is exactly `move a <b's slot>`.
    Pre-dispatched before the main parser for the same reason as `alias`.
    """
    parser = argparse.ArgumentParser(
        prog=f"{_prog_name()} move",
        description=(
            "Assign an account to a slot number. An empty slot relocates the "
            "account there and frees its old slot; an occupied slot swaps the "
            "two. Aliases, backups, and session history move with the account."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  ccswap move user@example.com 1   move an account onto shortcut 1
  ccswap move dev 1                by alias
  ccswap move 2 1                  by number (swaps if slot 1 is taken)
        """,
    )
    parser.add_argument("account", metavar="NUM|EMAIL|ALIAS", help="Account to move")
    parser.add_argument("slot", metavar="SLOT", help="Destination slot number")
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")
    args = parser.parse_args(argv)

    try:
        switcher = ClaudeAccountSwitcher(debug=args.debug)
        _guard_root(switcher)
        num_src, num_target, swapped = switcher.move_account(args.account, args.slot)
        data = switcher._get_sequence_data() or {}
        accounts = data.get("accounts", {})
        if num_src == num_target:
            email = accounts.get(num_target, {}).get("email", "")
            print(f"{dimmed('Already in')} slot {num_target}: {email}")
        elif swapped:
            print(f"{accent('Swapped')} Account {num_src} and Account {num_target}:")
            for num in sorted((num_src, num_target), key=int):
                email = accounts.get(num, {}).get("email", "")
                print(f"  {num}: {email}")
        else:
            email = accounts.get(num_target, {}).get("email", "")
            print(f"{accent('Moved')} {email} to slot {num_target}")
    except ClaudeSwitchError as e:
        error(f"Error: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        print(f"\n{dimmed('Operation cancelled')}")
        sys.exit(130)


def _alias_command(argv: list[str]) -> None:
    """Handle `cswap alias [NUM|EMAIL] [NAME] [--unset]`.

    With no arguments, lists all aliases. Otherwise sets (or, with --unset,
    removes) the alias for the given account. Pre-dispatched before the main
    parser for the same reason as `map` (the main parser's required
    mutually-exclusive group can't hold a positional subcommand).
    """
    parser = argparse.ArgumentParser(
        prog=f"{_prog_name()} alias",
        description=(
            "Set, remove, or list a short display alias for an account. "
            "Once set, the alias can be used anywhere an account number or "
            "email is accepted (switch, remove, run, map)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  ccswap alias 2 dev
  ccswap alias user@example.com dev
  ccswap alias 2 --unset
  ccswap alias                         # list all aliases
        """,
    )
    parser.add_argument(
        "account",
        nargs="?",
        metavar="NUM|EMAIL",
        help="Account to alias (number or email). Omit to list aliases.",
    )
    parser.add_argument(
        "alias_name",
        nargs="?",
        metavar="NAME",
        help="Alias to set (letters, digits, ., -, _; not purely numeric).",
    )
    parser.add_argument("--unset", action="store_true", help="Remove the account's alias")
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")
    args = parser.parse_args(argv)

    if args.unset and args.alias_name:
        parser.error("--unset does not take a NAME argument")
    if args.unset and args.account is None:
        parser.error("NUM|EMAIL is required with --unset")
    if args.account is not None and not args.unset and not args.alias_name:
        parser.error("NAME is required (or pass --unset to remove the alias)")

    try:
        switcher = ClaudeAccountSwitcher(debug=args.debug)
        _guard_root(switcher)

        if args.account is None:
            rows = switcher.list_aliases()
            if not rows:
                print(dimmed("No aliases set"))
                return
            print(bolded("Aliases:"))
            for num, alias_name, email in rows:
                print(f"  {num}: {alias_name} {muted(f'({email})')}")
            return

        if args.unset:
            account_num = switcher.unset_alias(args.account)
            print(f"{accent('Removed alias')} for Account {account_num}")
        else:
            account_num, normalized = switcher.set_alias(args.account, args.alias_name)
            print(f"{accent('Set alias')} '{normalized}' for Account {account_num}")
    except ClaudeSwitchError as e:
        error(f"Error: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        print(f"\n{dimmed('Operation cancelled')}")
        sys.exit(130)


def _run_standby(switcher, label: str, account: str | None, unset: bool) -> None:
    """Shared body of every ``standby [NUM|EMAIL] [--unset]`` command."""
    if account is None:
        rows = switcher.standby_accounts()
        if not rows:
            print(dimmed(f"No {label} accounts on standby"))
            return
        print(bolded(f"{label} standby accounts:"))
        for num, email in rows:
            print(f"  {num}: {email}")
        return
    num, email = switcher.set_account_standby(account, not unset)
    verb = "is a regular account again" if unset else "is on standby"
    print(f"{accent(f'{label} Account {num}')} ({email}) {verb}.")


def _standby_parser(prog: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            "Mark an account as standby: auto-switch and 'switch --strategy' "
            "land on it only when no regular account qualifies. With no "
            "account, list the standby accounts."
        ),
    )
    parser.add_argument("account", nargs="?", metavar="NUM|EMAIL")
    parser.add_argument("--unset", action="store_true", help="Make the account regular again")
    return parser


def _standby_command(argv: list[str]) -> None:
    """Handle `cswap standby [NUM|EMAIL] [--unset]` (Claude accounts)."""
    parser = _standby_parser(f"{_prog_name()} standby")
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")
    args = parser.parse_args(argv)
    if args.unset and args.account is None:
        parser.error("NUM|EMAIL is required with --unset")
    try:
        switcher = ClaudeAccountSwitcher(debug=args.debug)
        _guard_root(switcher)
        _run_standby(switcher, "Claude", args.account, args.unset)
    except ClaudeSwitchError as e:
        error(f"Error: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        print(f"\n{dimmed('Operation cancelled')}")
        sys.exit(130)


class _LazyVersionAction(argparse._VersionAction):
    """argparse's version action, but the version is read only when --version is passed."""

    def __call__(self, parser, namespace, values, option_string=None):
        self.version = f"%(prog)s {ccswap.__version__}"
        super().__call__(parser, namespace, values, option_string)


class _CodexRunParser(argparse.ArgumentParser):
    """Keep wrapper help on stderr and invalid arguments out of diagnostics."""

    def _print_message(self, message, file=None) -> None:
        super()._print_message(message, sys.stderr)

    def error(self, message) -> None:
        super().error("Invalid Codex run arguments; wrapper options must precede --.")


def _hub_command(argv: list[str]) -> None:
    from ccswap import hub

    parser = argparse.ArgumentParser(
        prog=f"{_prog_name()} hub",
        description=(
            "Serve ccswap's Claude and Codex usage over CLIProxyAPI's management API, "
            "so T3 Code can show it as a hub. Read-only: answers come from ccswap's "
            "usage store and no token leaves ccswap."
        ),
    )
    commands = parser.add_subparsers(dest="action", required=True)
    serve = commands.add_parser("serve", help="run the hub server")
    serve.add_argument("--host", default=hub.DEFAULT_HOST)
    serve.add_argument("--port", type=int, default=hub.DEFAULT_PORT)
    serve.add_argument("--debug", action="store_true")
    commands.add_parser("key", help="print the management key to paste into T3 Code")
    install = commands.add_parser("install", help="run the hub at login as a launchd service (macOS)")
    install.add_argument("--host", default=hub.DEFAULT_HOST)
    install.add_argument("--port", type=int, default=hub.DEFAULT_PORT)
    commands.add_parser("uninstall", help="stop and remove the hub service")
    commands.add_parser("status", help="show the hub service state")
    args = parser.parse_args(argv)
    if args.action in ("install", "uninstall", "status"):
        sys.exit(_hub_service(args))
    if args.action == "key":
        print(hub.ensure_key())
        print(dimmed(f"Stored in {hub.key_path()}. Delete that file to rotate it."), file=sys.stderr)
        return
    if not hub.is_loopback(args.host):
        warning(
            f"Listening on {args.host} without TLS: the management key travels in clear "
            "text. Prefer a loopback host behind an SSH tunnel or TLS proxy."
        )
    print(f"ccswap hub on http://{args.host}:{args.port} (Ctrl-C to stop)", file=sys.stderr)
    print(dimmed(f"In T3 Code, add a CLIProxyAPI hub with this URL and `{_prog_name()} hub key`."),
          file=sys.stderr)
    try:
        hub.serve(args.host, args.port, debug=args.debug)
    except OSError as exc:
        error(f"Error: cannot listen on {args.host}:{args.port}: {exc.strerror or exc}")
        sys.exit(1)
    except KeyboardInterrupt:
        pass


def _fleet_command(argv: list[str]) -> None:
    from ccswap import fleet_t3

    parser = argparse.ArgumentParser(
        prog=f"{_prog_name()} fleet",
        description=(
            "Audit T3 Code repository parity, host capacity, and keeper connectivity "
            "across your machines over SSH (read-only)."
        ),
    )
    commands = parser.add_subparsers(dest="action", required=True)
    audit = commands.add_parser(
        "audit",
        help="show active repos vs hosts and emit a read-only remediation plan",
    )
    audit.add_argument(
        "--hosts",
        action="append",
        default=None,
        metavar="HOST[,HOST...]",
        help="comma-separated or repeated SSH hosts (`local` for this machine; default: local + keeper host)",
    )
    audit.add_argument(
        "--days",
        type=int,
        default=fleet_t3.DEFAULT_DAYS,
        help=f"activity window in days (default: {fleet_t3.DEFAULT_DAYS})",
    )
    audit.add_argument(
        "--min-threads",
        type=int,
        default=1,
        help="minimum total threads in window to include a repo (default: 1)",
    )
    audit.add_argument(
        "--exclude",
        action="append",
        default=None,
        metavar="REPO[,REPO...]",
        help="exclude repos by canonical key, owner/repo, slug, or project title",
    )
    audit.add_argument(
        "--timeout",
        type=int,
        default=fleet_t3.DEFAULT_TIMEOUT_S,
        help=f"per-host probe timeout in seconds (default: {fleet_t3.DEFAULT_TIMEOUT_S})",
    )
    audit.add_argument("--json", action="store_true", help="print full audit report as JSON")
    args = parser.parse_args(argv)
    if args.days < 1:
        error("Error: --days must be at least 1")
        sys.exit(2)
    if args.min_threads < 0:
        error("Error: --min-threads must be non-negative")
        sys.exit(2)
    try:
        report = fleet_t3.run_fleet_audit(
            hosts=args.hosts,
            days=args.days,
            min_threads=args.min_threads,
            excludes=args.exclude,
            timeout=args.timeout,
        )
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            print(fleet_t3.format_audit_report(report))
        sys.exit(0)
    except (ClaudeSwitchError, ValueError, OSError) as exc:
        error(f"Error: {exc}")
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)


def _keeper_command(argv: list[str]) -> None:
    from ccswap import keeper, keeper_files

    parser = argparse.ArgumentParser(
        prog=f"{_prog_name()} keeper",
        description=(
            "Sign in once on one always-on machine and lend the logins to your others "
            "over SSH. Only the keeper renews them. It can also keep CLAUDE.md and "
            "AGENTS.md the same on every machine."
        ),
    )
    commands = parser.add_subparsers(dest="action", required=True)
    for action, text in (("login", "sign an account in on this keeper"),
                         ("remove", "forget an account on this keeper")):
        sub = commands.add_parser(action, help=text)
        sub.add_argument("provider", choices=keeper.PROVIDERS)
        sub.add_argument("name", help="a short name for the account, such as work")
    lease = commands.add_parser("lease", help="print a login for a borrowing machine (used over SSH)")
    lease.add_argument("provider", choices=keeper.PROVIDERS)
    lease.add_argument("--current", metavar="NAME")
    lease.add_argument("--prefer", metavar="NAME")
    commands.add_parser("exchange-files", help="reconcile shared files from stdin (used over SSH)")
    connect = commands.add_parser("connect", help="choose what this machine gets from a keeper")
    connect.add_argument("host", help="the keeper's SSH host name, or 'local' on the keeper itself")
    connect.add_argument("providers", nargs="*", metavar="PROVIDER", help=", ".join(keeper.PROVIDERS))
    connect.add_argument("--prefer", action="append", default=[], metavar="PROVIDER=NAME",
                         help="account to use while it has quota left")
    connect.add_argument("--files", nargs="*", metavar="PATH",
                         help=f"share these files (default: {', '.join(keeper_files.DEFAULT_FILES)})")
    sync = commands.add_parser("sync", help="borrow logins and exchange shared files now")
    sync.add_argument("--replace", action="store_true",
                      help="back up this machine's own login and borrow instead")
    sync.add_argument("--use", choices=("mine", "theirs", "keeper"), help="settle files changed on both sides")
    commands.add_parser("run", help="renew and sync every 30 minutes, in this terminal")
    commands.add_parser("install", help="do that at login as a launchd service (macOS)")
    commands.add_parser("uninstall", help="stop and remove the service")
    commands.add_parser("status", help="show the kept logins, what is borrowed, and the service")
    args = parser.parse_args(argv)
    try:
        guard = _sigterm_saves_renewals if args.action in ("run", "lease", "sync") else contextlib.nullcontext
        with guard():
            sys.exit(_keeper_action(args))
    except (ClaudeSwitchError, OSError) as exc:
        error(f"Error: {exc}")
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)


def _keeper_action(args) -> int:
    from ccswap import keeper, keeper_files, launch_agent

    if args.action == "login":
        keeper.login(args.provider, args.name)
        print(f"Signed in {args.provider}/{args.name} on this keeper.")
    elif args.action == "remove":
        keeper.remove(args.provider, args.name)
        print(f"Removed {args.provider}/{args.name}. Machines that borrowed it keep their copy until it expires.")
    elif args.action == "lease":
        if sys.stdout.isatty():
            raise keeper.KeeperError("a lease is a working login; it is not printed to a terminal")
        print(json.dumps(keeper.lease(args.provider, args.current, args.prefer)))
    elif args.action == "exchange-files":
        try:
            request = json.loads(sys.stdin.buffer.read())
        except ValueError as exc:
            raise keeper.KeeperError("the request was not JSON") from exc
        print(json.dumps(keeper_files.exchange(request)))
    elif args.action == "connect":
        prefer = {}
        for item in args.prefer:
            provider, _, name = item.partition("=")
            if provider not in args.providers or not name:
                raise keeper.KeeperError(f"--prefer {item}: use PROVIDER=NAME with a provider you listed")
            prefer[provider] = name
        unknown = [p for p in args.providers if p not in keeper.PROVIDERS]
        if unknown:
            raise keeper.KeeperError(f"unknown provider {unknown[0]}; use {', '.join(keeper.PROVIDERS)}")
        files = [keeper_files.from_argument(p) for p in (args.files or keeper_files.DEFAULT_FILES)]
        if args.files is None:
            files = []
        if not args.providers and not files:
            raise keeper.KeeperError("name a provider to borrow, or pass --files")
        keeper.connect(args.host, args.providers, prefer, files)
        print(f"Connected to {args.host}. Next: `{_prog_name()} keeper sync`.")
    elif args.action == "sync":
        done, problems = keeper.sync(replace=args.replace)
        try:
            more, failed = keeper_files.sync_files(args.use)
        except ClaudeSwitchError as exc:
            more, failed = [], [str(exc)]
        for line in done + more:
            print(line)
        for line in problems + failed:
            error(f"Error: {line}")
        return 1 if problems or failed else 0
    elif args.action == "run":
        while True:
            done, problems = keeper.run_once()
            for line in done:
                print(time.strftime("%F %T"), line, flush=True)
            for line in problems:
                print(time.strftime("%F %T"), line, file=sys.stderr, flush=True)
            time.sleep(keeper.INTERVAL_S)
    elif args.action == "install":
        result = launch_agent.install(label=launch_agent.KEEPER_LABEL)
        print(f"Keeper service installed ({result['label']}).")
        print(f"  plist: {result['plist']}")
        print(f"  logs:  {result['stderr_log']}")
    elif args.action == "uninstall":
        result = launch_agent.uninstall(label=launch_agent.KEEPER_LABEL)
        removed = result["was_loaded"] or result["removed_plist"]
        print("Keeper service removed." if removed else "Keeper service was not installed.")
    else:
        for row in keeper.status_rows():
            left = row["expires_at"]
            life = "no end date" if left is None else f"token good for {(left - time.time()) / 86400:.1f} days"
            used = "usage unknown" if row["used"] is None else f"{row['used']:.0f}% used"
            print(f"{row['provider']}/{row['account']}: {life}, {used}")
        config = keeper.client_config()
        if config:
            print(f"Keeper: {config['host']}")
            for provider, entry in config["providers"].items():
                print(f"  {provider}: {entry.get('account') or 'not synced yet'}")
            for path in config.get("files") or {}:
                print(f"  ~/{path}")
        if sys.platform == "darwin":
            return _print_service_status(
                launch_agent.status(label=launch_agent.KEEPER_LABEL), "Keeper", "keeper install")
    return 0


def _hub_service(args) -> int:
    """Handle ``hub install|uninstall|status``, like ``auto --install-service``."""
    from ccswap import hub, launch_agent

    label = launch_agent.HUB_LABEL
    try:
        if args.action == "install":
            if not hub.is_loopback(args.host):
                warning(f"The service will listen on {args.host} without TLS.", file=sys.stderr)
            hub.ensure_key()
            result = launch_agent.install(
                label=label, extra_args=("--host", args.host, "--port", str(args.port))
            )
            print(f"Hub service installed ({result['label']}) on http://{args.host}:{args.port}.")
            print(f"  plist: {result['plist']}")
            print(f"  logs:  {result['stderr_log']}")
            print(dimmed(
                f"It starts at login from now on. Paste `{_prog_name()} hub key` into T3 Code. "
                "`ccswap upgrade` restarts it on the new build."
            ))
            return 0
        if args.action == "uninstall":
            result = launch_agent.uninstall(label=label)
            removed = result["was_loaded"] or result["removed_plist"]
            print("Hub service removed." if removed else "Hub service was not installed.")
            return 0
        return _print_service_status(launch_agent.status(label=label), "Hub", "hub install")
    except ClaudeSwitchError as exc:
        error(f"Error: {exc}")
        return 1


def _guard_command(argv: list[str]) -> None:
    """Handle ``ccswap guard serve|status|install|uninstall``."""
    from ccswap import guard
    from ccswap.settings import load_guard_settings

    cfg = load_guard_settings(paths.get_backup_root())
    parser = argparse.ArgumentParser(
        prog=f"{_prog_name()} guard",
        description=(
            "Run a local loopback ANTHROPIC_BASE_URL proxy that streams "
            "Claude Code requests to Anthropic and blocks paid extra usage "
            "with a synthetic HTTP 429 once standard quota is exhausted."
        ),
    )
    commands = parser.add_subparsers(dest="action", required=True)
    serve = commands.add_parser("serve", help="run the loopback guard proxy")
    serve.add_argument("--host", default=guard.DEFAULT_HOST)
    serve.add_argument("--port", type=int, default=cfg.port)
    serve.add_argument("--debug", action="store_true")
    install = commands.add_parser("install", help="run the guard proxy at login as a launchd service (macOS)")
    install.add_argument("--host", default=guard.DEFAULT_HOST)
    install.add_argument("--port", type=int, default=cfg.port)
    commands.add_parser("uninstall", help="stop and remove the guard service")
    status = commands.add_parser("status", help="show guard service and live proxy status")
    status.add_argument("--host", default=guard.DEFAULT_HOST)
    status.add_argument("--port", type=int, default=cfg.port)
    status.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    if args.action in ("install", "uninstall", "status"):
        sys.exit(_guard_service(args))

    if not guard.is_loopback(args.host):
        error(
            f"Error: ccswap guard refuses to bind to non-loopback address {args.host!r}. "
            "Use 127.0.0.1 or ::1."
        )
        sys.exit(1)
    try:
        guard.check_no_conflicting_base_url(args.host, args.port)
    except ValueError as exc:
        error(f"Error: {exc}")
        sys.exit(1)
    url = guard.format_url(args.host, args.port)
    print(
        f"ccswap guard on {url} "
        f"(blockExtraUsage={cfg.block_extra_usage}, threshold={cfg.block_threshold:.0f}%)",
        file=sys.stderr,
    )
    try:
        guard.serve(args.host, args.port, debug=args.debug)
    except ValueError as exc:
        error(f"Error: {exc}")
        sys.exit(1)
    except OSError as exc:
        error(
            f"Error: cannot listen on {guard.format_host_port(args.host, args.port)}: "
            f"{exc.strerror or exc}"
        )
        sys.exit(1)
    except KeyboardInterrupt:
        pass


def _print_guard_coverage(coverage: dict, url: str) -> None:
    """Print whether Claude Code is routed through the guard, and uncovered launchd jobs."""
    routing = coverage.get("routing")
    if routing == "routed":
        print(f"  coverage: routed through the guard ({coverage.get('source')})")
    elif routing == "conflict":
        print(
            f"  coverage: conflict, {coverage.get('source')} points at "
            f"{coverage.get('baseUrl')}, not this guard"
        )
    else:
        print(
            f"  coverage: not routed; add \"env\": {{\"ANTHROPIC_BASE_URL\": \"{url}\"}} "
            f"to {coverage.get('settingsPath')}"
        )
    if coverage.get("shellOverride"):
        print(f"  shell: ANTHROPIC_BASE_URL={coverage['shellOverride']} is set in this shell, not the guard")
    for agent in coverage.get("launchAgents") or []:
        if agent.get("noAutoPick"):
            print(f"  launchd: {agent['label']} starts Claude Code without account auto-pick ({agent['plist']})")
        if agent.get("bypass"):
            print(f"  launchd: {agent['label']} bypasses the guard: {agent['bypass']} ({agent['plist']})")


def _guard_service(args) -> int:
    from ccswap import guard, launch_agent

    label = launch_agent.GUARD_LABEL
    try:
        if args.action == "install":
            if not guard.is_loopback(args.host):
                raise ClaudeSwitchError(
                    f"ccswap guard refuses to bind to non-loopback address {args.host!r}."
                )
            try:
                guard.check_no_conflicting_base_url(args.host, args.port)
            except ValueError as exc:
                raise ClaudeSwitchError(str(exc)) from exc
            result = launch_agent.install(
                label=label, extra_args=("--host", args.host, "--port", str(args.port))
            )
            url = guard.format_url(args.host, args.port)
            print(f"Guard service installed ({result['label']}) on {url}.")
            print(f"  plist: {result['plist']}")
            print(f"  logs:  {result['stderr_log']}")
            print(dimmed(
                f"Point Claude Code at ANTHROPIC_BASE_URL={url}."
            ))
            return 0
        if args.action == "uninstall":
            result = launch_agent.uninstall(label=label)
            removed = result["was_loaded"] or result["removed_plist"]
            print("Guard service removed." if removed else "Guard service was not installed.")
            return 0
        url = guard.format_url(args.host, args.port)
        health = guard.health_check(args.host, args.port)
        coverage = guard.coverage_report(args.host, args.port)
        if getattr(args, "json", False):
            svc = launch_agent.status(label=label) if sys.platform == "darwin" else None
            print(json.dumps({
                "url": url,
                "healthy": health is not None,
                "health": health,
                "service": svc,
                "coverage": coverage,
            }, indent=2))
            return 0 if health is not None else 1
        code = 0
        if sys.platform == "darwin":
            code = _print_service_status(launch_agent.status(label=label), "Guard", "guard install")
        if health is not None:
            tripped = len(health.get("trippedAccounts") or health.get("trippedTokens") or {})
            threshold = health.get("blockThreshold")
            threshold_part = (
                f", threshold={threshold:g}%"
                if isinstance(threshold, (int, float)) and not isinstance(threshold, bool)
                else ""
            )
            print(
                f"  proxy: {url} "
                f"(forwarded={health.get('forwardedRequests', 0)}, "
                f"blocked={health.get('blockedRequests', 0)}, "
                f"tripped_accounts={tripped}{threshold_part})"
            )
            _print_guard_coverage(coverage, url)
            return 0
        print(dimmed(f"  proxy: not responding at {url}"))
        _print_guard_coverage(coverage, url)
        return code if code != 0 else 1
    except ClaudeSwitchError as exc:
        error(f"Error: {exc}")
        return 1


def _new_provider(spec, debug: bool = False):
    return spec.factory(debug=debug)


def _print_provider_list(switcher, json_output: bool = False, sort: str | None = None) -> None:
    if hasattr(switcher, "list_accounts"):
        switcher.list_accounts(json_output=json_output, sort=sort)
    else:  # usage-only providers expose just the payload
        print(json.dumps(switcher.list_payload(sort), indent=2))


def _exec_agy(tail: list[str], env_updates: dict[str, str]) -> None:
    """Replace this process with ``agy`` (or run as a child on Windows)."""
    from ccswap.agy import resolve_cli

    binary = resolve_cli()
    env = dict(os.environ)
    env.update(env_updates)
    if sys.platform == "win32":
        from ccswap import spawn

        result = spawn.run([binary, *tail], env=env)
        sys.exit(result.returncode)
    os.execvpe(binary, [binary, *tail], env)


def _agy_run_command(argv: list[str]) -> None:
    """Handle ``ccswap agy run [NUM|EMAIL] [flags] [-- <agy args>]``."""
    if "--" in argv:
        split = argv.index("--")
        head, tail = list(argv[:split]), list(argv[split + 1 :])
    else:
        head, tail = list(argv), []
    # Strip the leading 'run' verb token while keeping any options around it.
    for idx, token in enumerate(head):
        if token == "run":
            head.pop(idx)
            break

    parser = argparse.ArgumentParser(
        prog=f"{_prog_name()} agy run",
        description=(
            "Launch Antigravity CLI ('agy') with an isolated per-account token "
            "profile while preserving shared conversation state. Without "
            "--gemini-dir, agy runs with HOME pointed at a per-account stage "
            "under ~/.claude-swap-backup/agy/sessions whose top-level entries "
            "link back to the real home (except .gemini), and SSH_TTY is set "
            "for the session."
        ),
    )
    parser.add_argument(
        "account",
        nargs="?",
        metavar="NUM|EMAIL",
        help="Saved Antigravity account to run (number or email).",
    )
    parser.add_argument(
        "--auto-pick",
        action="store_true",
        help=(
            "Pick the Antigravity account with the lowest usage under the autoswitch "
            "threshold, spreading launches made within 15s of each other."
        ),
    )
    parser.add_argument(
        "--fail-closed",
        action="store_true",
        help=(
            "Implies --auto-pick; exit with status 3 instead of launching plain agy "
            "when no account has room."
        ),
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress informational notices on stderr before exec'ing agy.",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable debug logging",
    )
    args = parser.parse_args(head)

    with contextlib.redirect_stdout(sys.stderr):
        _agy_run_launch(args, tail)


def _agy_run_launch(args: argparse.Namespace, tail: list[str]) -> None:
    """Resolve an Antigravity account, stage its isolated directory, and exec agy."""
    try:
        from ccswap.agy import AgyAccountSwitcher, AgyError
        from ccswap.codex_autoswitch import _codex_gates
        from ccswap.settings import load_guard_settings, load_run_settings, load_settings

        if tail in (["--version"], ["-v"], ["--help"], ["-h"]):
            _exec_agy(tail, {})
            return

        provider = AgyAccountSwitcher(debug=args.debug)
        backup_root = paths.get_backup_root()
        run_cfg = load_run_settings(backup_root)
        settings = load_settings(backup_root)
        fail_closed = args.fail_closed or run_cfg.fail_closed
        # Like `ccswap run`: fail-closed must pick or exit 3, never fall back to plain agy.
        want_auto_pick = args.auto_pick or run_cfg.auto_pick or fail_closed

        num: str | None = None
        if args.account is not None:
            data = provider._roster()
            num = provider._resolve(args.account, data)
        elif want_auto_pick:
            hard_ceiling = (
                load_guard_settings(backup_root).block_threshold if fail_closed else None
            )
            picked = provider.auto_pick_account(
                threshold=settings.threshold,
                reserve_5h=run_cfg.reserve_percent_5h,
                reserve_7d=run_cfg.reserve_percent_7d,
                record_lease=True,
                hard_ceiling=hard_ceiling,
                gates=_codex_gates(settings, "agy"),
                strategy=settings.strategy,
            )
            if picked is not None:
                num, pick_email, count, used = picked
                if not args.quiet:
                    mode = load_ui_settings(backup_root).effective_quota_display
                    quota = mode.label(used) if used is not None else "usage unknown"
                    print(
                        dimmed(
                            f"ccswap agy run: picked account {num} ({pick_email}), "
                            f"{count} other launch{'' if count == 1 else 'es'} in the last 15s, {quota}"
                        )
                    )
            else:
                if fail_closed:
                    error(
                        "ccswap agy run: no Antigravity account has room under the "
                        "autoswitch threshold; refusing to launch (--fail-closed)."
                    )
                    sys.exit(3)
                if not args.quiet:
                    print(
                        dimmed(
                            "ccswap agy run: no Antigravity account has room — "
                            "launching default agy."
                        )
                    )
                _exec_agy(tail, {})
                return
        else:
            # AGY keeps no activeAccountNumber in its roster: the active
            # account is the saved one matching the native login.
            data = provider._roster()
            active = None
            if data.get("accounts"):
                try:
                    login = provider._native()
                except AgyError:
                    login = None
                active = provider._matching(data, login.credential) if login else None
            if active is None:
                _exec_agy(tail, {})
                return
            num = active

        _, rewritten_tail, env_updates = provider.stage_session_dir(num, tail)
        _exec_agy(rewritten_tail, env_updates)
    except ClaudeSwitchError as exc:
        error(f"Error: {exc}")
        sys.exit(1)
    except KeyboardInterrupt:
        print(f"\n{dimmed('Operation cancelled')}")
        sys.exit(130)


def _provider_command(spec, argv: list[str]) -> None:
    """Handle ``ccswap <provider> <verb>`` for any registered provider.

    Offers only the verbs the provider's capabilities allow. A provider with
    its own parser (``spec.cli``, e.g. Codex with run/redeem) keeps it.
    """
    if spec.cli is not None:
        spec.cli(argv)
        return
    if spec.id == "agy" and next((arg for arg in argv if not arg.startswith("-")), None) == "run":
        _agy_run_command(argv)
        return
    caps = spec.capabilities
    parser = argparse.ArgumentParser(prog=f"{_prog_name()} {spec.id}")
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("list", "status", "usage"):
        commands.add_parser(action).add_argument("--json", action="store_true")
    commands.add_parser("add")
    if caps.switch:
        switch = commands.add_parser("switch")
        switch.add_argument("account", metavar="NUM|EMAIL",
                            nargs="?" if caps.strategies else None)
        if caps.strategies:
            switch.add_argument("--strategy", choices=list(caps.strategies))
        switch.add_argument("--json", action="store_true")
    if caps.disable:
        for action in ("disable", "enable"):
            commands.add_parser(action).add_argument("account", metavar="NUM|EMAIL")
    if caps.standby:
        standby = commands.add_parser("standby")
        standby.add_argument("account", nargs="?", metavar="NUM|EMAIL")
        standby.add_argument("--unset", action="store_true")
    remove = commands.add_parser("remove")
    remove.add_argument("account", metavar="NUM|EMAIL")
    remove.add_argument("--yes", action="store_true")
    args = parser.parse_args(argv)
    if args.action == "standby" and args.unset and args.account is None:
        parser.error("NUM|EMAIL is required with --unset")
    if args.action == "switch" and args.account is None and not caps.strategies:
        parser.error("the following arguments are required: NUM|EMAIL")
    switcher = _new_provider(spec)
    if args.action in ("usage", "status") and not hasattr(
        switcher, "usage_status" if args.action == "usage" else "status"
    ):
        parser.error(f"{spec.label} has no '{args.action}' command")
    try:
        if args.action == "add":
            switcher.add_account()
        elif args.action == "remove":
            switcher.remove_account(args.account, assume_yes=args.yes)
        elif args.action in ("disable", "enable"):
            switcher.set_account_disabled(args.account, args.action == "disable")
        elif args.action == "standby":
            _run_standby(switcher, spec.label, args.account, args.unset)
        elif args.action == "switch":
            if args.account is None:
                payload = switcher.switch(strategy=args.strategy, json_output=args.json)
            else:
                payload = switcher.switch_to(args.account, json_output=args.json)
            if args.json:
                print(json.dumps(payload, indent=2))
        elif args.action == "list":
            _print_provider_list(switcher, json_output=args.json)
        else:
            method = switcher.status if args.action == "status" else switcher.usage_status
            method(json_output=args.json)
    except ClaudeSwitchError as exc:
        if getattr(args, "json", False):
            print(json.dumps(error_envelope(exc)))
        else:
            error(f"Error: {exc}")
        sys.exit(1)
    except OSError:
        exc = ClaudeSwitchError(f"Cannot access {spec.label} account storage")
        if getattr(args, "json", False):
            print(json.dumps(error_envelope(exc)))
        else:
            error(str(exc))
        sys.exit(1)


def _codex_resume_command(codex_args: list[str]) -> None:
    """Handle ``ccswap codex resume [<codex resume args>]``.

    Moves Codex's background server to the selected account if a switch had to
    leave it alone, then becomes ``codex resume``. A server that can't be moved
    is reported, but never keeps the session from opening.
    """
    from ccswap import codex_daemon as cd
    from ccswap.codex import _codex_restart_hint
    from ccswap.codex_binary import resolve_codex_binary

    try:
        command = [*resolve_codex_binary(os.environ), "resume", *codex_args]
    except ClaudeSwitchError as exc:
        error(f"Error: {exc}")
        sys.exit(1)
    if "--no-daemon" not in codex_args:  # that session reads auth.json itself
        try:
            switcher = CodexAccountSwitcher()
            outcome = cd.prepare_launch(
                switcher.codex_home, switcher.backup_dir, switcher.current_account_number())
        except (ClaudeSwitchError, OSError):
            outcome = cd.UNKNOWN
        if outcome == cd.RESTARTED:
            print(dimmed(_codex_restart_hint(outcome)), file=sys.stderr, flush=True)
        elif outcome not in (None, cd.NOT_RUNNING):
            warning(_codex_restart_hint(outcome), file=sys.stderr)
    sys.stdout.flush()
    sys.stderr.flush()
    try:
        if sys.platform == "win32":
            from ccswap import spawn

            sys.exit(spawn.run(command).returncode)
        os.execv(command[0], command)
    except OSError as exc:
        error(f"Error: Could not start Codex: {exc}")
        sys.exit(1)


def _codex_command(argv: list[str]) -> None:
    """Handle ``cswap codex`` account management commands."""
    from ccswap import codex_models

    action = next((arg for arg in argv if not arg.startswith("-")), None)
    if action == "resume" and not {"-h", "--help"} & set(argv[:argv.index("resume")]):
        # Everything after it is Codex's own.
        _codex_resume_command(argv[argv.index("resume") + 1:])
        return
    is_run = action == "run"
    parser_type = _CodexRunParser if is_run else argparse.ArgumentParser
    parser = parser_type(
        prog=f"{_prog_name()} codex",
        description=(
            "Manage file-backed Codex CLI accounts. Run 'codex login' for an "
            "account, then use 'ccswap codex add' to save it."
        ),
    )
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")
    subcommands = parser.add_subparsers(dest="action", required=True)
    codex_models.add_parser(subcommands)
    for name, help_text in (
        ("list", "List managed Codex accounts"),
        ("status", "Show active Codex account"),
        ("usage", "Fetch Codex subscription usage and diagnostic errors"),
    ):
        command = subcommands.add_parser(name, help=help_text)
        command.add_argument("--json", action="store_true")
    check = subcommands.add_parser(
        "check",
        help="Exit 0 if Codex may start without spending credits (75 refuse, 69 unknown)",
        description=(
            "Decide whether a Codex launch would run on plan quota. Exits 0 when "
            "quota is left, 75 when the 5-hour or weekly window is at 98%% or the "
            "plan allowance is used up (the launch would spend credits), and 69 "
            "when there is no fresh reading. Launchers call this before Codex starts."
        ),
    )
    check.add_argument("--json", action="store_true")
    check.add_argument(
        "--override", action="store_true",
        help="Record a deliberate launch past a refusal (logs and notifies; the exit code is unchanged)",
    )
    bench = subcommands.add_parser(
        "bench", help="Measure live Codex launches on the active account (uses quota)",
        allow_abbrev=False,
    )
    bench.add_argument("--model", required=True)
    bench.add_argument("--effort", required=True,
                       choices=("minimal", "low", "medium", "high", "xhigh", "max", "ultra"))
    bench.add_argument("--runs", type=int, choices=range(1, 13), default=1)
    bench.add_argument("--parallel", type=int, choices=range(1, 5), default=1)
    run = subcommands.add_parser("run", help="Run Codex as a saved account", allow_abbrev=False)
    run.add_argument("account", nargs="?", metavar="NUM|EMAIL")
    run.add_argument("--require-session", action="store_true",
                     help="Refuse the unisolated default-login shortcut")
    run.add_argument("--shared", action="store_true",
                     help="Join a live session, accepting refresh-token races")


    # Dispatched above; listed here for --help.
    subcommands.add_parser(
        "resume", help="Run 'codex resume' on the selected account, even right after a switch")
    redeem = subcommands.add_parser(
        "redeem-reset", help="Redeem one banked reset for a saved Codex account"
    )
    redeem.add_argument("account", metavar="NUM|EMAIL")
    redeem.add_argument("--yes", action="store_true", help="Skip confirmation")
    redeem.add_argument("--json", action="store_true")
    add = subcommands.add_parser("add", help="Save the current Codex login")
    add.add_argument("--slot", type=int, metavar="N")
    switch = subcommands.add_parser("switch", help="Switch to the next or named Codex account")
    switch.add_argument("account", nargs="?", metavar="NUM|EMAIL")
    switch.add_argument("--json", action="store_true")
    switch.add_argument(
        "--strategy",
        choices=["best", "next-available", "consume-first"],
        help=(
            "With bare 'switch': pick the Codex target by remaining 5h/Weekly quota. "
            "'best' jumps to the account with the most headroom; "
            "'next-available' rotates to the next account, skipping any at their limit; "
            "'consume-first' jumps to the account with headroom whose weekly "
            "window resets soonest, so no quota is lost at a reset"
        ),
    )
    remove = subcommands.add_parser("remove", help="Remove a saved Codex account")
    remove.add_argument("account", metavar="NUM|EMAIL")
    remove.add_argument("--yes", action="store_true", help="Skip confirmation")
    for verb, what in (("disable", "Skip a saved Codex account when switching"), ("enable", "Use a disabled Codex account again")):
        subcommands.add_parser(verb, help=what).add_argument("account", metavar="NUM|EMAIL")
    standby = subcommands.add_parser(
        "standby", help="Mark a Codex account as a reserve, or list the reserves"
    )
    standby.add_argument("account", nargs="?", metavar="NUM|EMAIL")
    standby.add_argument("--unset", action="store_true", help="Make the account regular again")
    auto = subcommands.add_parser(
        "auto",
        help="Switch Codex accounts when the active quota nears its limit",
        description=(
            "Watch Codex subscription usage and select a better saved account. "
            "A Codex session already running must be restarted after a switch; "
            "Codex's background server is restarted when none is running."
        ),
    )
    auto.add_argument("--once", action="store_true", help="Evaluate once and exit")
    auto.add_argument("--json", action="store_true", help="Emit JSONL events")
    auto.add_argument("--interval", type=float, metavar="SECONDS")
    auto.add_argument("--threshold", type=float, metavar="PCT")
    auto.add_argument("--cooldown", type=float, metavar="SECONDS")
    auto.add_argument("--dry-run", action="store_true", help="Report decisions without switching")
    boundary = argv.index("--") if "--" in argv else len(argv)
    # Keep the child tail out of parsing and diagnostics.
    args = parser.parse_args(argv[:boundary] if is_run else argv)
    codex_args = argv[boundary + 1:]
    if args.action == "switch" and args.account and args.strategy:
        parser.error("--strategy can only be used with bare 'switch'")
    if args.action == "standby" and args.unset and args.account is None:
        parser.error("NUM|EMAIL is required with --unset")

    if args.action == "redeem-reset" and args.json and not args.yes:
        parser.error("--json requires --yes")

    if args.action == "model":
        codex_models.execute(args, parser)
        return

    try:
        if args.action == "run":
            from pathlib import Path

            from ccswap.codex_session import refuse_inherited_home, run_session

            refuse_inherited_home(os.environ)
            switcher = CodexAccountSwitcher(debug=args.debug)
            sys.exit(run_session(switcher, args.account, require_session=args.require_session,
                                 shared=args.shared, codex_args=codex_args,
                                 env=os.environ, cwd=Path.cwd()))
        if args.action == "bench":
            from ccswap.codex_bench import run as run_bench
            from ccswap.codex_session import refuse_inherited_home

            refuse_inherited_home(os.environ)
            sys.exit(run_bench(CodexAccountSwitcher(debug=args.debug), args))
        switcher = CodexAccountSwitcher(debug=args.debug)
        if args.action == "check":
            from ccswap import codex_gate
            from ccswap.settings import load_settings

            decision = codex_gate.check(switcher, load_settings(switcher.backup_dir))
            if args.override and not decision.allowed:
                codex_gate.record_override(switcher, decision)
            if args.json:
                print(json.dumps(decision.to_json()))
            else:
                verdict = "allowed" if decision.allowed else "refused"
                print(f"Codex {verdict}: {decision.reason}",
                      file=sys.stdout if decision.allowed else sys.stderr)
            sys.exit(decision.code)
        if args.action == "list":
            switcher.list_accounts(json_output=args.json)
        elif args.action == "status":
            switcher.status(json_output=args.json)
        elif args.action == "usage":
            switcher.usage_status(json_output=args.json)
        elif args.action == "redeem-reset":
            switcher.redeem_reset(args.account, assume_yes=args.yes, json_output=args.json)
        elif args.action == "add":
            switcher.add_account(slot=args.slot)
        elif args.action == "remove":
            switcher.remove_account(args.account, assume_yes=args.yes)
        elif args.action in ("disable", "enable"):
            switcher.set_account_disabled(args.account, args.action == "disable")
        elif args.action == "standby":
            _run_standby(switcher, "Codex", args.account, args.unset)
        elif args.action == "auto":
            import time as _time

            from ccswap.autoswitch import TickOutcome
            from ccswap.codex_autoswitch import CodexAutoSwitchEngine
            from ccswap.printer import accent, yellowed
            from ccswap.settings import load_settings, merged_with_cli

            def emit(event) -> None:
                if args.json:
                    print(json.dumps(event.to_json()), flush=True)
                    return
                stamp = _time.strftime("%H:%M:%S")
                line = event.human(load_ui_settings(switcher.backup_dir).effective_quota_display)
                if event.kind == "switch":
                    line = accent(line)
                elif event.kind in ("error", "codex-restart-needed"):
                    line = yellowed(line)
                else:
                    line = dimmed(line)
                print(f"{stamp}  {line}", flush=True)

            settings = merged_with_cli(load_settings(switcher.backup_dir), args)
            engine = CodexAutoSwitchEngine(
                switcher, settings, emit, dry_run=args.dry_run
            )
            stopped_by = _arm_stop_signals(engine.stop)
            _claim_or_exit(engine, args.json)
            if args.once:
                outcome = engine.tick()
                if not args.dry_run:
                    _spawn_codex_reload_retry()  # no loop here to watch for the exit
                if outcome is TickOutcome.NO_ACTION and stopped_by:
                    _exit_auto(128 + stopped_by[0])
                _exit_auto(outcome.value)
            if not args.json:
                with contextlib.suppress(OSError):
                    print(
                        dimmed(
                            f"Codex auto-switch running: threshold {settings.threshold:.0f}%, "
                            f"every {settings.interval_seconds:.0f}s"
                            f"{' (dry-run)' if args.dry_run else ''} — Ctrl-C to stop"
                        )
                    )
            code = engine.run_loop()
            if signal.SIGINT in stopped_by:
                _say_auto_stopped(args.json)
                code = 130
            _exit_auto(code)
        else:
            if args.account:
                result = switcher.switch_to(args.account, json_output=args.json)
            else:
                result = switcher.switch(strategy=args.strategy, json_output=args.json)
            if args.json:
                print(json.dumps(result, indent=2))
    except ClaudeSwitchError as exc:
        if getattr(args, "json", False):
            print(json.dumps(error_envelope(exc)))
        else:
            error(f"Error: {exc}")
        sys.exit(1)
    except KeyboardInterrupt:
        if args.action != "auto":
            raise
        _say_auto_stopped(args.json)
        _exit_auto(130)
    except OSError:
        if args.action != "run":
            raise
        error("Cannot initialize the Codex run; no new session writer started.")
        sys.exit(1)


class _OpenCodeUltraRunParser(argparse.ArgumentParser):
    """Keep wrapper diagnostics on stderr so stdout stays clean for opencode."""

    def _print_message(self, message, file=None) -> None:
        super()._print_message(message, sys.stderr)


def _read_json_input(file_path: str | None) -> object:
    if file_path and file_path != "-":
        try:
            with open(file_path, encoding="utf-8") as fh:
                raw = fh.read()
        except OSError as exc:
            raise ClaudeSwitchError(f"Cannot read JSON input file {file_path}: {exc}") from None
    else:
        raw = sys.stdin.read()
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise ClaudeSwitchError(f"Invalid JSON input: {exc}") from None


def _opencode_ultra_command(argv: list[str]) -> None:
    """Handle ``ccswap opencode-ultra`` custody, metering, and isolated runner commands."""
    from ccswap.opencode_ultra import OpenCodeUltraAccountSwitcher

    is_run = next((arg for arg in argv if not arg.startswith("-")), None) == "run"
    boundary = argv.index("--") if "--" in argv else len(argv)
    parse_argv = argv[:boundary] if is_run else argv
    opencode_args = argv[boundary + 1 :] if is_run else []

    parser_cls = _OpenCodeUltraRunParser if is_run else argparse.ArgumentParser
    parser = parser_cls(
        prog=f"{_prog_name()} opencode-ultra",
        description="Manage isolated per-account OpenCode Google AI Ultra accounts.",
    )
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")
    sub = parser.add_subparsers(dest="action", required=True)

    login = sub.add_parser("login", aliases=["add"], help="Enroll a personal @gmail.com Google AI Ultra account")
    login.add_argument("--reauth", metavar="NUM|EMAIL", help="Re-authenticate an existing slot in place")
    login.add_argument("--json", action="store_true")

    for name, help_text in (
        ("list", "List enrolled OpenCode Ultra accounts and 30d spend"),
        ("status", "Show OpenCode Ultra pool and live session status"),
        ("usage", "Show 30d spend and exhaustion status"),
    ):
        sub.add_parser(name, help=help_text).add_argument("--json", action="store_true")

    run = sub.add_parser("run", help="Exec opencode under isolated XDG custody", allow_abbrev=False)
    run.add_argument("account_pos", nargs="?", metavar="NUM|EMAIL")
    run.add_argument("--account", dest="account_opt", metavar="NUM|EMAIL")
    run.add_argument("--auto-pick", action="store_true")
    run.add_argument("--strategy", choices=("lowest-spend", "sticky"), default="lowest-spend")
    run.add_argument("--fail-closed", action="store_true")
    run.add_argument("--quiet", action="store_true")
    run.add_argument(
        "--credit-key", metavar="ID", default=None, help="Run on a Gemini API credit key instead of an Ultra slot"
    )
    run.add_argument(
        "--no-credit-fallback",
        action="store_true",
        help="Do not fall back to Gemini API credit keys when no Ultra slot is available",
    )

    keys = sub.add_parser("keys", help="Gemini API prepaid credit keys (fallback after Ultra slots)")
    keys_sub = keys.add_subparsers(dest="keys_action", required=True)
    keys_sub.add_parser("list", help="List credit keys, cycle spend, and status").add_argument(
        "--json", action="store_true"
    )
    k_add = keys_sub.add_parser("add", help="Enroll a key from a key FILE (never a pasted value)")
    k_add.add_argument("id", metavar="ID")
    k_add.add_argument("--key-file", required=True, metavar="PATH")
    # None means: keep the current value on --replace, else the default (day 1, $95, $100).
    k_add.add_argument("--reset-day", type=int, default=None, help="Day the credits renew (default 1)")
    k_add.add_argument("--ceiling", type=float, default=None, metavar="USD", help="Cycle spend ceiling (default 95)")
    k_add.add_argument("--grant", type=float, default=None, metavar="USD", help="Monthly grant (default 100)")
    k_add.add_argument("--replace", action="store_true", help="Rotate the key stored under ID")
    k_add.add_argument("--json", action="store_true")
    k_set = keys_sub.add_parser("set", help="Change a key's reset day, ceiling, or grant")
    k_set.add_argument("id", metavar="ID")
    k_set.add_argument("--reset-day", type=int, default=None)
    k_set.add_argument("--ceiling", type=float, default=None, metavar="USD")
    k_set.add_argument("--grant", type=float, default=None, metavar="USD")
    k_probe = keys_sub.add_parser("probe", help="Probe keys (at most once per key every 6h)")
    k_probe.add_argument("id", nargs="?", metavar="ID")
    k_probe.add_argument("--force", action="store_true", help="Ignore the 6h rate limit for this key")
    k_probe.add_argument("--json", action="store_true")
    k_rec = keys_sub.add_parser("record-spend", help="Record spend made on a key outside ccswap")
    k_rec.add_argument("id", metavar="ID")
    k_rec.add_argument("--model", required=True)
    k_rec.add_argument("--input", type=int, default=0)
    k_rec.add_argument("--cached", type=int, default=0)
    k_rec.add_argument("--output", type=int, default=0)
    k_rec.add_argument("--cost", type=float, default=None, metavar="USD")
    k_rec.add_argument("--entry-id", default=None)
    k_rec.add_argument("--at", default=None, metavar="ISO")
    k_rec.add_argument("--source", default="external")
    k_mark = keys_sub.add_parser("record-status", help="Record Google's verdict for a key seen elsewhere")
    k_mark.add_argument("id", metavar="ID")
    k_mark.add_argument("kind", choices=("depleted", "free-tier", "ok"))
    k_mark.add_argument("--at", default=None, metavar="ISO")
    for verb in ("disable", "enable"):
        keys_sub.add_parser(verb, help=f"{verb.capitalize()} a credit key for fallback").add_argument("id")
    k_rm = keys_sub.add_parser("remove", help="Remove a key from custody (its ledger is kept)")
    k_rm.add_argument("id", metavar="ID")
    k_rm.add_argument("--yes", action="store_true")

    sub.add_parser("export-cred", help="Export an idle slot's google-ai-plan credential JSON").add_argument(
        "account", metavar="NUM|EMAIL"
    )

    reconcile = sub.add_parser(
        "reconcile-cred", help="Three-way reconcile a shadow credential back into canonical custody"
    )
    reconcile.add_argument("account", metavar="NUM|EMAIL")
    reconcile.add_argument("--file", metavar="PATH", help="Read JSON payload from file instead of stdin")

    rec_usage = sub.add_parser(
        "record-usage", help="Append externally captured session_message rows to usage-sidecar-<slot>.jsonl"
    )
    rec_usage.add_argument("account", metavar="NUM|EMAIL")
    rec_usage.add_argument("--file", metavar="PATH", help="Read JSON array from file instead of stdin")

    rec_402 = sub.add_parser("record-402", help="Record monthly HTTP 402 exhaustion for a slot")
    rec_402.add_argument("account", metavar="NUM|EMAIL")
    rec_402.add_argument("--resets-at", required=True, metavar="ISO")
    rec_402.add_argument("--message", default=None)
    rec_402.add_argument("--at", default=None, metavar="ISO")

    rec_inel = sub.add_parser("record-ineligible", help="Mark a slot as pilot_expired / ineligible")
    rec_inel.add_argument("account", metavar="NUM|EMAIL")
    rec_inel.add_argument("--message", default=None)

    clr_exh = sub.add_parser("clear-exhausted", help="Clear stored 402 exhaustion state for a slot")
    clr_exh.add_argument("account", metavar="NUM|EMAIL")

    standby = sub.add_parser("standby", help="Mark a slot as standby or list standby slots")
    standby.add_argument("account", nargs="?", metavar="NUM|EMAIL")
    standby.add_argument("--unset", action="store_true")

    for verb, help_text in (
        ("disable", "Disable a slot from auto-pick"),
        ("enable", "Re-enable a disabled slot"),
    ):
        sub.add_parser(verb, help=help_text).add_argument("account", metavar="NUM|EMAIL")

    remove = sub.add_parser("remove", help="Remove an enrolled OpenCode Ultra account")
    remove.add_argument("account", metavar="NUM|EMAIL")
    remove.add_argument("--yes", action="store_true")

    doctor = sub.add_parser("doctor", help="Audit custody permissions, configs, client settings, and wrappers")
    doctor.add_argument("--json", action="store_true")
    doctor.add_argument(
        "--client-settings",
        metavar="PATH",
        type=Path,
        help="Also audit a client settings JSON file that lists providerInstances",
    )

    args = parser.parse_args(parse_argv)
    if args.action == "standby" and args.unset and args.account is None:
        parser.error("NUM|EMAIL is required with --unset")

    switcher = OpenCodeUltraAccountSwitcher(debug=args.debug)
    try:
        if args.action == "run":
            account = args.account_opt if args.account_opt is not None else args.account_pos
            if account is not None and args.auto_pick:
                parser.error("--account and --auto-pick cannot be combined")
            switcher.exec_run(
                opencode_args,
                account=account,
                auto_pick=args.auto_pick,
                strategy=args.strategy,
                fail_closed=args.fail_closed,
                quiet=args.quiet,
                credit_key=args.credit_key,
                credit_fallback=not args.no_credit_fallback,
            )
            return
        if args.action == "keys":
            _opencode_ultra_keys(switcher, args)
            return
        if args.action in ("login", "add"):
            result = switcher.login(reauth=args.reauth)
            if args.json:
                print(json.dumps(result, indent=2))
            elif result.get("reauthenticated"):
                print(f"Re-authenticated OpenCode Ultra account {result['number']}: {result['email']}")
            else:
                suffix = f" (exhausted until {result['resetsAt']})" if result.get("exhausted") else ""
                print(f"Enrolled OpenCode Ultra account {result['number']}: {result['email']}{suffix}")
        elif args.action == "list":
            switcher.list_accounts(json_output=args.json)
        elif args.action == "status":
            switcher.status(json_output=args.json)
        elif args.action == "usage":
            switcher.usage_status(json_output=args.json)
        elif args.action == "export-cred":
            print(json.dumps(switcher.export_cred(args.account)))
        elif args.action == "reconcile-cred":
            payload = _read_json_input(args.file)
            print(json.dumps(switcher.reconcile_cred(args.account, payload)))
        elif args.action == "record-usage":
            rows = _read_json_input(args.file)
            print(json.dumps(switcher.record_usage(args.account, rows)))
        elif args.action == "record-402":
            state = switcher.record_402(
                args.account, resets_at=args.resets_at, message=args.message, at_ts=args.at
            )
            print(json.dumps(state))
        elif args.action == "record-ineligible":
            state = switcher.record_ineligible(args.account, message=args.message)
            print(json.dumps(state))
        elif args.action == "clear-exhausted":
            state = switcher.clear_exhausted(args.account)
            print(json.dumps(state))
        elif args.action == "standby":
            _run_standby(switcher, "OpenCode Ultra", args.account, args.unset)
        elif args.action in ("disable", "enable"):
            switcher.set_account_disabled(args.account, args.action == "disable")
        elif args.action == "remove":
            switcher.remove_account(args.account, assume_yes=args.yes)
        elif args.action == "doctor":
            report = switcher.doctor(client_settings_path=args.client_settings)
            if args.json:
                print(json.dumps(report, indent=2))
            else:
                for chk in report["checks"]:
                    mark = "OK" if chk["ok"] else "FAIL"
                    print(f"[{mark}] {chk['name']}: {chk['detail']}")
            if not report["ok"]:
                sys.exit(1)
    except ClaudeSwitchError as exc:
        if args.action == "run" and getattr(args, "fail_closed", False):
            print(f"ccswap opencode-ultra run: {exc}", file=sys.stderr)
            sys.exit(3)
        if getattr(args, "json", False):
            print(json.dumps(error_envelope(exc)))
        else:
            error(f"Error: {exc}")
        sys.exit(1)
    except KeyboardInterrupt:
        print(f"\n{dimmed('Operation cancelled')}", file=sys.stderr)
        sys.exit(130)


def _opencode_ultra_keys(switcher, args) -> None:
    """``ccswap opencode-ultra keys ...``: Gemini API credit-key custody and ledgers."""
    from pathlib import Path

    from ccswap.gemini_credits import _parse_iso

    pool = switcher.credit_keys
    act = args.keys_action
    as_json = getattr(args, "json", False)
    if act == "list":
        rows = pool.list_status()
        if as_json:
            print(json.dumps({"schemaVersion": 1, "creditKeys": rows}, indent=2))
        elif not rows:
            print("No Gemini API credit keys enrolled")
        else:
            switcher._print_credit_rows(rows)
    elif act == "add":
        result = pool.enroll(
            args.id,
            Path(args.key_file),
            reset_day=args.reset_day,
            ceiling_usd=args.ceiling,
            grant_usd=args.grant,
            replace=args.replace,
        )
        if as_json:
            print(json.dumps(result, indent=2))
        else:
            verb = "Enrolled" if result["created"] else "Updated"
            print(f"{verb} Gemini API credit key {result['id']} (#{result['number']})")
    elif act == "set":
        print(json.dumps(pool.update_settings(
            args.id, reset_day=args.reset_day, ceiling_usd=args.ceiling, grant_usd=args.grant
        )))
    elif act == "probe":
        ids = [pool.resolve(args.id)] if args.id else pool.ordered_ids()
        results = [pool.probe(k, force=args.force) for k in ids]
        if as_json:
            print(json.dumps({"probes": results}, indent=2))
        else:
            for r in results:
                if r.get("probed"):
                    print(f"key {r['id']}: HTTP {r['httpStatus']} -> {r['result']}")
                else:
                    nxt = f", next {r['nextProbeAt']}" if r.get("nextProbeAt") else ""
                    print(f"key {r['id']}: not probed ({r['reason']}{nxt})")
    elif act == "record-spend":
        print(json.dumps(pool.record_spend(
            args.id,
            model=args.model,
            input_tokens=args.input,
            cached_tokens=args.cached,
            output_tokens=args.output,
            cost_usd=args.cost,
            entry_id=args.entry_id,
            at=args.at,
            source=args.source,
        )))
    elif act == "record-status":
        at = _parse_iso(args.at) if args.at else None
        if args.at and at is None:
            raise ClaudeSwitchError(f"Invalid --at timestamp: {args.at!r}")
        state = pool.mark(args.id, args.kind, at=at)
        print(json.dumps({"id": pool.resolve(args.id), **state}))
    elif act in ("disable", "enable"):
        row = pool.update_settings(args.id, disabled=act == "disable")
        print(f"{'Disabled' if act == 'disable' else 'Enabled'} Gemini API credit key {row['id']}")
    elif act == "remove":
        key_id = pool.resolve(args.id)
        if not args.yes and input(f"Remove Gemini API credit key {key_id}? [y/N] ").lower() != "y":
            return
        pool.remove(key_id)
        print(f"Removed Gemini API credit key {key_id} (spend ledger kept)")


@contextlib.contextmanager
def _sigterm_saves_renewals():
    """Exit on SIGTERM the way Ctrl-C does, so a renewal out in a worker
    thread is still saved. Antigravity recovers a rotated login
    after the process dies, and unwinding its call would discard it."""
    previous = signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def _list_dispatch(claude_switcher: "ClaudeAccountSwitcher", args) -> dict | None:
    """Run ``list`` across providers, honoring ``--provider`` and ``--json``.

    A single provider in ``--json`` mode returns that provider's bare payload,
    so scripts on the old Claude-only ``list --json`` migrate by adding
    ``--provider claude``. ``all`` (the default) nests providers under
    ``claude``/``codex``/``agy`` keys. Human mode prints one section per provider and
    never triggers Claude's interactive first-run inside the merged view.
    """
    from ccswap import providers as registry

    provider = args.provider
    if provider == "claude":
        with _sigterm_saves_renewals():
            return claude_switcher.list_accounts(
                show_token_status=args.token_status, json_output=args.json, sort=args.sort
            )
    if provider != "all":
        switcher = _new_provider(registry.get(provider), args.debug)
        if args.json:
            return switcher.list_payload(args.sort)
        _print_provider_list(switcher, sort=args.sort)
        return None

    if args.json:
        return _list_all_json(claude_switcher, args)

    for index, spec in enumerate(registry.PROVIDERS.values()):
        if index:
            print()
        print(bolded(spec.label))
        if spec.id != "claude":
            _print_provider_list(_new_provider(spec, args.debug), sort=args.sort)
        elif claude_switcher.sequence_file.exists():
            with _sigterm_saves_renewals():
                claude_switcher.list_accounts(
                    show_token_status=args.token_status, json_output=False, sort=args.sort
                )
        else:
            print(dimmed("  No Claude Code accounts."))
    return None


def _list_all_json(claude_switcher, args) -> dict:
    """Every provider's section plus ``providers[]``; one failure nulls only
    its own section. Raises the last error when every provider failed."""
    from ccswap import providers as registry
    from ccswap.json_output import provider_entry

    def section(spec):
        if spec.id == "claude":  # needs show_token_status
            with _sigterm_saves_renewals():
                return claude_switcher.list_accounts(
                    show_token_status=args.token_status, json_output=True, sort=args.sort
                )
        return _new_provider(spec, args.debug).list_payload(args.sort)

    out: dict = {}
    entries = []
    last_exc: Exception | None = None
    for pid, spec in registry.PROVIDERS.items():
        try:
            out[pid] = section(spec)
            entries.append(provider_entry(spec, out[pid]))
        except Exception as exc:  # one provider must not sink the others
            last_exc = exc
            out[pid] = None
            entries.append(provider_entry(spec, None, str(exc) or type(exc).__name__))
    if last_exc is not None and all(v is None for v in out.values()):
        raise last_exc
    out["providers"] = entries
    return out


def _gate_banner(settings) -> str:
    """Suffix for the auto-loop banner when any gate has its own threshold."""
    from ccswap.settings import parse_model_thresholds

    parts = []
    if settings.threshold_5h is not None:
        parts.append(f"5h {settings.threshold_5h:g}%")
    if settings.threshold_7d is not None:
        parts.append(f"7d {settings.threshold_7d:g}%")
    if settings.weekly_threshold is not None:
        parts.append(f"weekly {settings.weekly_threshold:g}%")
    for name, pct in parse_model_thresholds(settings.model_thresholds):
        parts.append(f"{name} {pct:g}%")
    if not parts:
        return ""
    return ", gates " + " / ".join(parts)


_EMIT_LOCK = threading.Lock()


def _emit_line(line: str) -> None:
    """Write one whole output line for `auto`.

    With Antigravity on, the Claude loop and the Antigravity thread both emit.
    print() writes the text and the newline separately, so two lines could
    interleave and break the one-object-per-line `--json` contract. One locked
    write per line keeps each line intact.
    """
    with _EMIT_LOCK:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


# How long shutdown waits quietly before saying it is waiting on a side engine.
_SIDE_STOP_GRACE_S = 0.5


def _arm_stop_signals(stop) -> list[int]:
    """Make the first Ctrl-C or SIGTERM call ``stop``; a second Ctrl-C aborts.

    Without a handler KeyboardInterrupt lands anywhere in the check, such as
    between the switch and the record of it, and the next engine then sees no
    cooldown. Armed before the first tick, ``--once`` included. Returns the
    list the signals received are added to.
    """
    stopped_by: list[int] = []

    def first(signum: int) -> None:
        stopped_by.append(signum)
        stop()

    def interrupt(*_) -> None:
        signal.signal(signal.SIGINT, signal.default_int_handler)
        first(signal.SIGINT)
        # os.write, not print: this can interrupt a print to the same stream.
        with contextlib.suppress(OSError):
            os.write(2, b"\nStopping after this check. Ctrl-C again quits now.\n")

    # A repeated SIGTERM only asks again: aborting could cut a switch in half.
    signal.signal(signal.SIGTERM, lambda *_: first(signal.SIGTERM))
    signal.signal(signal.SIGINT, interrupt)
    return stopped_by


def _say_auto_stopped(json_output: bool) -> None:
    with contextlib.suppress(OSError):
        print(
            f"\n{dimmed('Auto-switch stopped')}",
            file=sys.stderr if json_output else sys.stdout,
        )


def _exit_auto(code: int) -> NoReturn:
    # Text a failed write left buffered would make Python's exit flush exit 120.
    for stream in filter(None, (sys.stdout, sys.stderr)):
        try:
            stream.flush()
        except OSError:
            os.dup2(os.open(os.devnull, os.O_WRONLY), stream.fileno())
    sys.exit(code)


def _claim_or_exit(engine, json_output: bool) -> None:
    """Take the engine's lock before announcing a start, or stop here.

    Exits 0, not 1: launchd relaunches a `ccswap auto` service that exits
    non-zero every 10 seconds, and another engine running is not a fault."""
    try:
        engine.claim()
    except LockError as e:
        with contextlib.suppress(OSError):
            if json_output:
                print(json.dumps(error_envelope(e)))
            else:
                error(f"Error: {e}")
        _exit_auto(0)


def _claimed(side_engine) -> bool:
    """Whether a side engine (Antigravity, Codex) got its lock; a busy one
    is reported and skipped, so Claude switching keeps running."""
    from ccswap.autoswitch import ErrorEvent, _deliver

    try:
        side_engine.claim()
    except LockError as e:
        _deliver(side_engine, ErrorEvent(message=str(e), transient=False))
        return False
    return True


def _run_side_loop(side_engine) -> None:
    """A side engine's loop in its thread (see :func:`_claimed`)."""
    if _claimed(side_engine):
        side_engine.run_loop()


def _stop_side_thread(
    side_engine, side_thread, json_output: bool = False, label: str = "Antigravity"
) -> None:
    """Stop a side engine's loop and wait for its in-flight tick.

    A tick can be mid-way through `switch_to` moving the native login, or
    holding the provider lock for a `/usage` read. Exiting under it would
    kill that work at an arbitrary point, so shutdown waits for the tick to
    return. run_loop checks the stop flag before every tick, so the join ends
    as soon as the current tick does.
    """
    if side_thread is None:
        return
    side_engine.stop()
    side_thread.join(timeout=_SIDE_STOP_GRACE_S)
    if side_thread.is_alive():
        # A /usage read can take up to a minute; say so instead of looking hung.
        note = dimmed(f"Waiting for the {label} check to finish. Ctrl-C again quits now.")
        with contextlib.suppress(OSError):
            if json_output:
                print(note, file=sys.stderr, flush=True)
            else:
                _emit_line(note)
        side_thread.join()


def _auto_command(argv: list[str]) -> None:
    """Handle `cswap auto [--once] [--json] [...]`.

    Pre-dispatched before the main parser is built, like `run` (and with the
    same limitation: `auto` must be the first argument). Runs the auto-switch
    engine — a foreground loop by default, or a single evaluate-and-maybe-
    switch tick with --once whose exit code reports the outcome (for cron/
    systemd timers): 0 switched, 1 error, 2 no action needed, 3 blocked
    (no viable target / all accounts exhausted).
    """
    import time as _time

    parser = argparse.ArgumentParser(
        prog=f"{_prog_name()} auto",
        description=(
            "Automatically switch accounts when the active one nears its "
            "5h/7d rate limit. Runs a foreground polling loop; use --once "
            "for a single tick (cron-friendly)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Exit codes with --once:
  0  switched to another account
  1  error (network trouble, lock contention, ...)
  2  no action needed
  3  blocked: wanted to switch but no viable target / all exhausted
  130/143  the check was stopped by Ctrl-C/SIGTERM

Examples:
  ccswap auto                       # foreground loop, switch at 90% used
  ccswap auto --threshold 80        # switch earlier
  ccswap auto --weekly-threshold 97 # let the 7d/model windows run higher
  ccswap auto --model Fable         # also switch when the Fable weekly limit is hit
  ccswap auto --json                # one JSON event per line (for scripts)
  ccswap auto --once; echo $?       # single tick, outcome in exit code
  ccswap auto --dry-run             # log decisions, never actually switch
  ccswap auto --antigravity         # also switch the shared Antigravity login
  ccswap auto --codex               # also switch Codex and alert on credit spend
  ccswap auto --install-service     # run at every login via launchd (macOS)

Defaults live in settings.json in the backup root; flags override them.
        """,
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Evaluate once, maybe switch, and exit (exit code = outcome)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit one machine-readable JSON event per line on stdout",
    )
    parser.add_argument(
        "--interval",
        type=float,
        metavar="SECONDS",
        help="Poll interval in loop mode (min 15; default 60)",
    )
    parser.add_argument(
        "--threshold",
        type=float,
        metavar="PCT",
        help=(
            "Switch when the active account's binding 5h/7d window reaches "
            "this utilization (40-99.9; default 90)"
        ),
    )
    parser.add_argument(
        "--weekly-threshold",
        type=float,
        metavar="PCT",
        help=(
            "Gate for the 7d and per-model windows, below threshold7d/"
            "modelThresholds (50-99.9; default: the threshold). A flag cannot "
            "unset a configured value; use 'ccswap config unset'"
        ),
    )
    parser.add_argument(
        "--cooldown",
        type=float,
        metavar="SECONDS",
        help="Minimum time between proactive switches (default 300)",
    )
    parser.add_argument(
        "--model",
        metavar="NAMES",
        help=(
            "Also switch when a per-model weekly limit is hit, not just the "
            "account-wide 5h/7d windows. One name or a comma-separated list "
            "(e.g. Fable, Opus, Sonnet, Haiku, or 'Fable,Opus'), or 'all' "
            "for every per-model window an account reports"
        ),
    )
    parser.add_argument(
        "--threshold-5h",
        type=float,
        metavar="PCT",
        help=(
            "5h gate (1.0-99.9). Unset uses --threshold. Any gate tripping "
            "switches, even if the others are fine"
        ),
    )
    parser.add_argument(
        "--threshold-7d",
        type=float,
        metavar="PCT",
        help="Weekly (7d) gate (1.0-99.9). Unset uses --threshold",
    )
    parser.add_argument(
        "--model-thresholds",
        metavar="NAME=PCT",
        help=(
            "Per-model gates, e.g. Fable=40 or Fable=40,Opus=70. A named "
            "model is watched even without --model; any gate tripping switches"
        ),
    )
    parser.add_argument(
        "--include-api-key-accounts",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Allow switching onto managed API-key accounts as a last resort "
            "(they bill per token; default: excluded)"
        ),
    )
    parser.add_argument(
        "--strategy",
        choices=("best", "consume-first"),
        default=None,
        help=(
            "Target selection: 'best' (most quota left; default) or "
            "'consume-first' (proactively use the account whose weekly window "
            "resets soonest)"
        ),
    )
    parser.add_argument(
        "--antigravity",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Also switch the shared Antigravity login on its Gemini quota, "
            "with the same threshold, gates, cooldown and strategy "
            "(default: autoswitch.antigravity, off)"
        ),
    )
    parser.add_argument(
        "--codex",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Also run Codex auto-switching, keep its usage readings fresh for "
            "`ccswap codex check`, and alert when Codex spends credits "
            "(default: autoswitch.codex, off)"
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Evaluate and report, but never switch or write state",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable debug logging",
    )
    parser.add_argument(
        "--install-service",
        action="store_true",
        help=(
            "Install a launchd LaunchAgent so auto-switching starts at login "
            "and restarts on crash (macOS)"
        ),
    )
    parser.add_argument(
        "--uninstall-service",
        action="store_true",
        help="Stop the LaunchAgent and remove its plist (macOS)",
    )
    parser.add_argument(
        "--service-status",
        action="store_true",
        help="Report whether the LaunchAgent is installed and running",
    )
    args = parser.parse_args(argv)

    service_action = args.install_service or args.uninstall_service or args.service_status
    if service_action:
        # The agent runs a bare `auto`, so anything else on this command line
        # would be dropped without a word.
        if len(argv) != 1:
            parser.error(
                "service flags take no other options; the service reads "
                "settings.json, so use 'ccswap config set' for thresholds"
            )

    from ccswap.autoswitch import AutoSwitchEngine, AutoSwitchEvent, TickOutcome
    from ccswap.printer import accent, yellowed
    from ccswap.settings import load_settings, merged_with_cli

    def jsonl_emit(event: AutoSwitchEvent, provider: str | None = None) -> None:
        payload = event.to_json()
        if provider is not None:
            payload["provider"] = provider
        _emit_line(json.dumps(payload))

    def human_emit(event: AutoSwitchEvent, prefix: str = "") -> None:
        stamp = _time.strftime("%H:%M:%S")
        line = prefix + event.human(load_ui_settings(switcher.backup_dir).effective_quota_display)
        if event.kind in ("switch", "burn-switch"):
            line = accent(line)
        elif event.kind in ("error", "account-quarantined", "relogin-required", "waste-warning",
                            "codex-restart-needed"):
            line = yellowed(line)
        elif event.kind in ("poll", "no-switch", "sleep"):
            line = dimmed(line)
        _emit_line(f"{stamp}  {line}")

    try:
        switcher = ClaudeAccountSwitcher(debug=args.debug)
        if sys.platform != "win32":
            if os.geteuid() == 0 and not switcher._is_running_in_container():
                error("Error: Do not run this script as root (unless running in a container)")
                sys.exit(1)

        if service_action:
            sys.exit(_auto_service(args))

        settings = merged_with_cli(load_settings(switcher.backup_dir), args)
        engine = AutoSwitchEngine(
            switcher,
            settings,
            jsonl_emit if args.json else human_emit,
            dry_run=args.dry_run,
        )

        agy_engine = None
        if settings.antigravity:
            from ccswap.agy import AgyAccountSwitcher
            from ccswap.agy_autoswitch import AgyAutoSwitchEngine

            agy_engine = AgyAutoSwitchEngine(
                AgyAccountSwitcher(debug=args.debug),
                settings,
                (lambda event: jsonl_emit(event, "agy"))
                if args.json
                else (lambda event: human_emit(event, "Antigravity: ")),
                dry_run=args.dry_run,
            )

        codex_engine = None
        if settings.codex_auto:
            from ccswap.codex import CodexAccountSwitcher
            from ccswap.codex_autoswitch import CodexAutoSwitchEngine

            codex_engine = CodexAutoSwitchEngine(
                CodexAccountSwitcher(debug=args.debug),
                settings,
                (lambda event: jsonl_emit(event, "codex"))
                if args.json
                else (lambda event: human_emit(event, "Codex: ")),
                dry_run=args.dry_run,
            )

        burn_coordinator = None
        from ccswap.burn_runner import BurnCoordinator, unpolled_burn_providers
        from ccswap.settings import load_burn_settings

        burn_settings = load_burn_settings(switcher.backup_dir)
        if burn_settings.enabled and len(burn_settings.peers) >= 2:
            unpolled = unpolled_burn_providers(burn_settings, settings)
            if unpolled:
                msg = (
                    f"Burn router references {', '.join(unpolled)} whose auto-switch "
                    "polling is disabled; cached readings may go stale."
                )
                logging.getLogger("ccswap").warning(msg)
                if not args.json:
                    warning(msg, file=sys.stderr)
            burn_coordinator = BurnCoordinator(
                switcher.backup_dir,
                settings,
                (lambda event: jsonl_emit(event, "burn"))
                if args.json
                else (lambda event: human_emit(event, "Burn: ")),
                dry_run=args.dry_run,
            )

        # (engine, thread name, label) for each engine beside Claude's.
        side_engines = [
            (side, name, label)
            for side, name, label in (
                (agy_engine, "ccswap-agy-auto", "Antigravity"),
                (codex_engine, "ccswap-codex-auto", "Codex"),
                (burn_coordinator, "ccswap-burn", "Burn"),
            )
            if side is not None
        ]

        def stop() -> None:
            engine.stop()
            for side, _name, _label in side_engines:
                side.stop()

        stopped_by = _arm_stop_signals(stop)
        _claim_or_exit(engine, args.json)
        if args.once:
            outcome = engine.tick()
            for side, _name, _label in side_engines:
                if not stopped_by and _claimed(side):
                    side.tick()  # the exit code stays Claude's outcome
            if codex_engine is not None and not args.dry_run:
                _spawn_codex_reload_retry()  # no loop here to watch for the exit
            if outcome is TickOutcome.NO_ACTION and stopped_by:
                # The check may have been cut short, so report the signal as a
                # shell does and not "no action needed".
                _exit_auto(128 + stopped_by[0])
            _exit_auto(outcome.value)

        if not args.json:
            # A lost line must not keep the loop from starting.
            with contextlib.suppress(OSError):
                print(
                    dimmed(
                        f"Auto-switch running: threshold {settings.threshold:.0f}%, "
                        f"every {settings.interval_seconds:.0f}s"
                        f"{_gate_banner(settings)}"
                        f"{', Antigravity on' if agy_engine is not None else ''}"
                        f"{', Codex on' if codex_engine is not None else ''}"
                        f"{', Burn on' if burn_coordinator is not None else ''}"
                        f"{' (dry-run)' if args.dry_run else ''} — Ctrl-C to stop"
                    )
                )
            from ccswap.claude_integration import account_dialog_hint_due

            if not args.dry_run and account_dialog_hint_due(switcher.backup_dir):
                with contextlib.suppress(OSError):
                    print(
                        muted(
                            "Claude Code may pause open sessions after an account "
                            "switch. To let them carry on, run `ccswap config set "
                            "claude.disableAccountDialog true` (false hides this note)."
                        ),
                        file=sys.stderr,
                    )
        side_threads = []
        for side, name, label in side_engines:
            # Its own thread: an Antigravity or Codex usage read can hold its
            # provider lock for up to a minute and must not delay Claude.
            # Carry this invocation's quota direction into its output.
            thread = threading.Thread(
                target=contextvars.copy_context().run, args=(_run_side_loop, side),
                name=name, daemon=True,
            )
            thread.start()
            side_threads.append((side, thread, label))
        try:
            code = engine.run_loop()
        finally:
            for side, thread, label in side_threads:
                side.stop()  # stop every loop first so the waits overlap
            for side, thread, label in side_threads:
                _stop_side_thread(side, thread, args.json, label)
        if signal.SIGINT in stopped_by:
            # Said here, not in the handler, which may run inside a print.
            _say_auto_stopped(args.json)
            code = 130
        _exit_auto(code)
    except ClaudeSwitchError as e:
        with contextlib.suppress(OSError):
            if args.json:
                print(json.dumps(error_envelope(e)))
            else:
                error(f"Error: {e}")
        _exit_auto(1)
    except KeyboardInterrupt:
        _say_auto_stopped(args.json)
        _exit_auto(130)


def _burn_command(argv: list[str]) -> None:
    """Handle ``ccswap burn [status|sync|add-peer|remove-peer|list-peers|clear-override]``."""
    import time as _time
    from dataclasses import replace as _replace

    from ccswap import paths
    from ccswap.burn import evaluate_burn
    from ccswap.burn_runner import collect_burn_snapshots, run_burn_once, unpolled_burn_providers
    from ccswap.burn_state import burn_state_lock, load_burn_state, save_burn_state
    from ccswap.settings import (
        BURN_PROVIDERS,
        load_burn_settings,
        load_settings,
        parse_burn_option,
        save_burn_peers,
        validate_burn_peer_dict,
    )
    from ccswap.t3_sync import resolve_t3_settings_path, validate_t3_instance

    parser = argparse.ArgumentParser(
        prog=f"{_prog_name()} burn",
        description="Rank opt-in interchangeable models by expiring weekly waste and sync T3 Code defaults.",
    )
    sub = parser.add_subparsers(dest="action")

    p_status = sub.add_parser("status", help="Show current cross-provider burn ranking and state")
    p_status.add_argument("--cached", action="store_true", help="Read cached disk usage only (no network)")
    p_status.add_argument("--json", action="store_true", help="Emit JSON output")

    p_sync = sub.add_parser("sync", help="Run one burn evaluation and T3 Code sync pass")
    p_sync.add_argument("--dry-run", action="store_true", help="Evaluate without writing state or T3 settings")
    p_sync.add_argument("--cached", action="store_true", help="Read cached disk usage only (no network)")
    p_sync.add_argument("--json", action="store_true", help="Emit JSON output")

    p_add = sub.add_parser("add-peer", help="Add an opt-in peer model to burn.peers")
    p_add.add_argument("id", help="Short peer slug (e.g. neon, claude, codex)")
    p_add.add_argument("--provider", required=True, choices=BURN_PROVIDERS, help="ccswap provider id")
    p_add.add_argument("--instance", required=True, dest="instance_id", help="T3 Code providerInstanceId")
    p_add.add_argument("--model", required=True, help="T3 Code model ID")
    p_add.add_argument(
        "--option",
        action="append",
        default=[],
        help="Model option key=value (repeatable, e.g. --option reasoningEffort=high)",
    )
    p_add.add_argument("--model-window", dest="model_window", default=None, help="Optional Claude scoped weekly window name")
    p_add.add_argument("--json", action="store_true", help="Emit JSON output")

    p_rm = sub.add_parser("remove-peer", help="Remove a peer from burn.peers")
    p_rm.add_argument("id", help="Peer slug to remove")
    p_rm.add_argument("--json", action="store_true", help="Emit JSON output")

    p_list = sub.add_parser("list-peers", help="List configured opt-in burn peers")
    p_list.add_argument("--json", action="store_true", help="Emit JSON output")

    p_clear = sub.add_parser("clear-override", help="Clear an active manual T3 override cooldown")
    p_clear.add_argument("--json", action="store_true", help="Emit JSON output")

    # Allow bare `ccswap burn [--json] [--cached]` as shorthand for `status`.
    if not argv or argv[0].startswith("-"):
        if not any(flag in argv for flag in ("-h", "--help")):
            argv = ["status", *argv]
    args = parser.parse_args(argv)
    backup_root = paths.get_backup_root()
    now = _time.time()

    try:
        if args.action == "list-peers":
            burn = load_burn_settings(backup_root)
            if args.json:
                print(json.dumps({
                    "enabled": burn.enabled,
                    "homePeer": burn.home_peer,
                    "t3Sync": burn.t3_sync,
                    "peers": [p.to_json() for p in burn.peers],
                }, indent=2))
                return
            if not burn.peers:
                print("No opt-in burn peers configured.")
                print(dimmed("Add peers with: ccswap burn add-peer <id> --provider <claude|codex|agy> --instance <t3-id> --model <model>"))
                return
            for p in burn.peers:
                home_tag = " [home]" if burn.home_peer == p.id else ""
                opts = ", ".join(f"{k}={v}" for k, v in p.options)
                opt_str = f" ({opts})" if opts else ""
                win_str = f" window={p.model_window}" if p.model_window else ""
                print(f"  {p.id}{home_tag}: {p.provider} -> {p.instance_id}/{p.model}{opt_str}{win_str}")
            return

        if args.action == "add-peer":
            burn = load_burn_settings(backup_root)
            opts = tuple(parse_burn_option(raw) for raw in args.option)
            new_peer = validate_burn_peer_dict({
                "id": args.id,
                "provider": args.provider,
                "instanceId": args.instance_id,
                "model": args.model,
                "options": [{"id": k, "value": v} for k, v in opts],
                "modelWindow": args.model_window,
            })
            if any(p.id == new_peer.id for p in burn.peers):
                raise ConfigError(f"burn peer {new_peer.id!r} already exists; remove it first")
            updated = (*burn.peers, new_peer)
            save_burn_peers(backup_root, updated)
            if args.json:
                print(json.dumps({"added": new_peer.to_json(), "count": len(updated)}, indent=2))
            else:
                print(f"Added burn peer '{new_peer.id}' ({new_peer.provider} -> {new_peer.instance_id}/{new_peer.model}).")
            return

        if args.action == "remove-peer":
            burn = load_burn_settings(backup_root)
            target_id = args.id.strip().lower()
            remaining = tuple(p for p in burn.peers if p.id != target_id)
            if len(remaining) == len(burn.peers):
                raise ConfigError(f"burn peer {target_id!r} not found")
            save_burn_peers(backup_root, remaining)
            if args.json:
                print(json.dumps({"removed": target_id, "count": len(remaining)}, indent=2))
            else:
                print(f"Removed burn peer '{target_id}'.")
            return

        if args.action == "clear-override":
            with burn_state_lock(backup_root):
                state = load_burn_state(backup_root)
                cleared = _replace(
                    state,
                    manual_override_until=None,
                    manual_override_observed_set=False,
                    manual_override_observed=None,
                    last_diagnostic=None,
                )
                save_burn_state(backup_root, cleared)
            if args.json:
                print(json.dumps({"cleared": True}, indent=2))
            else:
                print("Cleared burn manual-override cooldown.")
            return

        if args.action == "sync":
            result = run_burn_once(
                backup_root,
                now=now,
                dry_run=args.dry_run,
                fetch=not args.cached,
            )
            if args.json:
                print(json.dumps(result.to_json(), indent=2))
                return
            primary_id = result.decision.primary.id if result.decision.primary else "(none)"
            fb_id = result.decision.fallback.id if result.decision.fallback else "(none)"
            print(f"Burn sync [{result.status}]: primary={primary_id}, fallback={fb_id}")
            if result.diagnostic:
                print(f"  Note: {result.diagnostic}")
            elif result.decision.reason:
                print(f"  Reason: {result.decision.reason}")
            return

        # Default: status
        burn = load_burn_settings(backup_root)
        auto = load_settings(backup_root)
        state = load_burn_state(backup_root)
        snapshots = collect_burn_snapshots(
            backup_root,
            [p.provider for p in burn.peers],
            now,
            fetch=not args.cached,
        )
        t3_eligibility: dict[str, tuple[bool, str | None]] | None = None
        t3_path = resolve_t3_settings_path(burn.t3_settings_path)
        t3_note: str | None = None
        if burn.t3_sync:
            try:
                raw_t3 = json.loads(t3_path.read_text(encoding="utf-8"))
                if isinstance(raw_t3, dict):
                    t3_eligibility = {
                        p.id: validate_t3_instance(raw_t3, p) for p in burn.peers
                    }
                else:
                    t3_note = f"T3 settings {t3_path} is not a JSON object"
            except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
                t3_note = f"Could not read T3 settings {t3_path}: {exc}"

        decision = evaluate_burn(
            burn, auto, snapshots, state, now, t3_eligibility=t3_eligibility
        )
        override_remaining = (
            max(0, int(state.manual_override_until - now))
            if state.manual_override_until is not None and state.manual_override_until > now
            else 0
        )
        unpolled = unpolled_burn_providers(burn, auto)

        payload = {
            "enabled": burn.enabled,
            "t3Sync": burn.t3_sync,
            "t3SettingsPath": str(t3_path),
            "homePeer": burn.home_peer,
            "activePeer": state.active_peer,
            "manualOverridePaused": override_remaining > 0,
            "manualOverrideRemainingSeconds": override_remaining,
            "lastDiagnostic": t3_note or state.last_diagnostic,
            "unpolledProviders": list(unpolled),
            "decision": decision.to_json(),
        }
        if args.json:
            print(json.dumps(payload, indent=2))
            return

        print(
            f"Burn routing: {'enabled' if burn.enabled else 'disabled'} "
            f"(T3 sync: {'on' if burn.t3_sync else 'off'}, home: {burn.home_peer or '(unset)'})"
        )
        primary_id = decision.primary.id if decision.primary else "(none)"
        fb_id = decision.fallback.id if decision.fallback else "(none)"
        print(f"Decision [{decision.status}]: primary={primary_id}, fallback={fb_id} - {decision.reason}")
        if override_remaining > 0:
            print(f"Manual T3 override pause: {override_remaining}s remaining (clear with `ccswap burn clear-override`)")
        if unpolled:
            print(f"Warning: auto polling disabled for {', '.join(unpolled)}")
        if t3_note or state.last_diagnostic:
            print(f"Diagnostic: {t3_note or state.last_diagnostic}")
        if not decision.evaluations:
            print("  No peers configured.")
            return
        for ev in decision.evaluations:
            marker = "*" if decision.primary and ev.peer.id == decision.primary.id else " "
            if ev.eligible:
                rem = f"{ev.remaining_pct:.0f}% left" if ev.remaining_pct is not None else "?"
                days = f"{ev.days_left:.1f}d" if ev.days_left is not None else "?"
                acct = f" via {ev.driving_account.email} (advisory)" if ev.driving_account and ev.driving_account.email else ""
                tag = "URGENT" if ev.urgent else "ok"
                print(
                    f" {marker} {ev.peer.id:<10} {ev.peer.provider:<6} {ev.peer.instance_id}/{ev.peer.model} "
                    f"[{tag}] resets {days}, {rem} ({ev.burnable_pct:.0f}% burnable, {ev.urgency:.1f}%/d){acct}"
                )
            else:
                why = ev.t3_reason if not ev.t3_eligible else ev.unusable_reason
                print(
                    f" {marker} {ev.peer.id:<10} {ev.peer.provider:<6} {ev.peer.instance_id}/{ev.peer.model} "
                    f"[ineligible: {why}]"
                )
    except ClaudeSwitchError as exc:
        if getattr(args, "json", False):
            print(json.dumps(error_envelope(exc)))
        else:
            error(f"Error: {exc}")
        sys.exit(1)


def _config_command(argv: list[str]) -> None:
    """Handle `cswap config [list|get KEY|set KEY VALUE|unset KEY|path]`.

    Pre-dispatched before the main parser is built, like `run` and `auto`
    (same limitation: `config` must be the first argument). Edits
    settings.json in the backup root (or settings.local.json once someone has
    created it) with strict validation — unlike loading,
    which forgivingly clamps — so a typo'd key or out-of-range value errors
    loudly here instead of silently degrading at `cswap auto` time. `list`
    also names the keys a hand edit left in the file that nothing reads.
    """
    from ccswap.settings import (
        ACTION_KEYS,
        SETTING_SPECS,
        effective_settings,
        format_setting_value,
        load_usage_settings,
        parse_setting_value,
        set_setting,
        setting_spec,
        settings_write_path,
        unrecognized_keys,
        unset_setting,
    )

    key_lines = "\n".join(
        f"  {spec.dotted:<34}{spec.help} (default {format_setting_value(spec.default)})"
        for spec in SETTING_SPECS.values()
    )
    parser = argparse.ArgumentParser(
        prog=f"{_prog_name()} config",
        description=(
            "Read and edit ccswap settings (settings.json in the "
            "backup root)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"""
Keys:
{key_lines}

Examples:
  ccswap config                              # list effective settings
  ccswap config get autoswitch.threshold
  ccswap config set autoswitch.threshold 80
  ccswap config set autoswitch.weeklyThreshold 97  # 7d/model gate (threshold7d wins)
  ccswap config unset autoswitch.threshold   # back to the default
  ccswap config set claude.statusline on     # ccswap statusline in Claude Code
  ccswap config set claude.mod on            # install the ccswap mod
  ccswap config path                         # the file `set` writes
        """,
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON to stdout (with list or get)",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable debug logging",
    )
    sub = parser.add_subparsers(dest="action", metavar="{list,get,set,unset,path}")

    p_list = sub.add_parser("list", help="Show all effective settings (the default)")
    p_get = sub.add_parser("get", help="Print one setting's effective value")
    p_get.add_argument("key", metavar="KEY", help="Dotted key, e.g. autoswitch.threshold")
    for p in (p_list, p_get):
        # SUPPRESS: without it the subparser's False default would clobber a
        # pre-verb `cswap config --json` in the shared namespace.
        p.add_argument(
            "--json",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Emit machine-readable JSON to stdout",
        )
    p_set = sub.add_parser("set", help="Validate and persist one setting")
    p_set.add_argument("key", metavar="KEY")
    p_set.add_argument("value", metavar="VALUE")
    p_unset = sub.add_parser("unset", help="Remove one setting (revert to the default)")
    p_unset.add_argument("key", metavar="KEY")
    sub.add_parser(
        "path",
        help="Print the file `set` writes (settings.json, or "
        "settings.local.json once it exists)",
    )

    args = parser.parse_args(argv)
    json_mode = bool(getattr(args, "json", False))
    action = args.action or "list"
    if json_mode and action not in ("list", "get"):
        parser.error("--json can only be used with list or get")

    try:
        switcher = ClaudeAccountSwitcher(debug=args.debug)
        if sys.platform != "win32":
            if os.geteuid() == 0 and not switcher._is_running_in_container():
                error("Error: Do not run this script as root (unless running in a container)")
                sys.exit(1)
        root = switcher.backup_dir

        if action == "path":
            print(settings_write_path(root))
        elif action == "list":
            rows = effective_settings(root)
            ignored = unrecognized_keys(root)
            if json_mode:
                payload = {
                    "schemaVersion": 1,
                    "path": str(settings_write_path(root)),
                    "settings": [
                        {"key": spec.dotted, "value": value, "isSet": is_set}
                        for spec, value, is_set in rows
                    ],
                    "unrecognized": [
                        {"key": item.dotted, "suggestion": item.suggestion}
                        for item in ignored
                    ],
                }
                print(json.dumps(payload, indent=2))
            else:
                key_w = max(len(spec.dotted) for spec, _, _ in rows)
                val_w = max(len(format_setting_value(v)) for _, v, _ in rows)
                for spec, value, is_set in rows:
                    line = f"{spec.dotted:<{key_w}}  {format_setting_value(value):<{val_w}}"
                    print(line if is_set else f"{line}  {dimmed('(default)')}")
                for item in ignored:
                    warning(
                        f"Warning: settings.json: {item.describe()}",
                        file=sys.stderr,
                    )
        elif action == "get":
            spec = setting_spec(args.key)
            value, is_set = next(
                (v, s) for sp, v, s in effective_settings(root, spec.dotted) if sp is spec
            )
            if json_mode:
                payload = {
                    "schemaVersion": 1,
                    "key": spec.dotted,
                    "value": value,
                    "isSet": is_set,
                }
                print(json.dumps(payload, indent=2))
            else:
                print(format_setting_value(value))
        elif action in ("set", "unset") and args.key in ACTION_KEYS:
            # Action keys install/uninstall; unset means back to the default, off.
            from ccswap.claude_integration import set_enabled

            on = action == "set" and parse_setting_value(setting_spec(args.key), args.value)
            print(set_enabled(root, args.key, on))
        elif action == "set":
            if args.key == "credentials.backend":
                backend = parse_setting_value(setting_spec(args.key), args.value)
                if backend == "file":
                    switcher._refuse_incomplete_file_backend()
                else:
                    switcher._refuse_leaving_file_backend()
            raw_value = args.value
            if args.key in ("autoswitch.homeAccount", "autoswitch.creditFallback"):
                # Stored as email|organizationUuid: slot numbers shift when
                # accounts are removed, and one email can own several slots.
                _num, _email, _org = switcher.resolve_account(raw_value.strip())
                # The trailing "|" on a personal account pins "no org", so it
                # never matches an org seat that shares the email.
                raw_value = f"{_email}|{_org or ''}"
            value = set_setting(root, args.key, raw_value)
            print(f"{args.key} = {format_setting_value(value)}")
            if args.key == "credentials.backend":
                # Switchers intentionally pin this setting at construction. For
                # this just-completed command, update the local view so the
                # post-write residual warning reflects the new value.
                switcher.credential_backend = value
                switcher._warn_residual_keychain_items()
                print(dimmed(
                    "Restart any running ccswap auto, menubar, or TUI instance "
                    "to use the new credential backend."
                ))
            usage = load_usage_settings(root)
            if (
                args.key.startswith("usage.")
                and usage.fable_probe
                and not usage.header_probe
            ):
                # The Fable probe rides on the header probe's request cycle.
                print(
                    muted(
                        "usage.fableProbe does nothing until "
                        "usage.headerProbe is true"
                    ),
                    file=sys.stderr,
                )
        elif action == "unset":
            if args.key == "credentials.backend":
                switcher._refuse_leaving_file_backend()
            if unset_setting(root, args.key):
                spec = setting_spec(args.key)
                value, is_set = next(
                    (v, s) for sp, v, s in effective_settings(root) if sp is spec
                )
                # With settings.local.json in play, settings.json may still set it.
                now = (
                    f"now {format_setting_value(value)}, from settings.json"
                    if is_set
                    else f"default: {format_setting_value(spec.default)}"
                )
                print(f"{args.key} unset ({now})")
                if args.key == "credentials.backend":
                    print(dimmed(
                        "Restart any running ccswap auto, menubar, or TUI instance "
                        "to use the new credential backend."
                    ))
            else:
                spec = setting_spec(args.key)
                from_base = any(s for sp, _, s in effective_settings(root) if sp is spec)
                why = (
                    "is set in settings.json, which this command does not write"
                    if from_base
                    else "is not set"
                )
                print(muted(f"{args.key} {why}; nothing to do"), file=sys.stderr)
    except ClaudeSwitchError as e:
        if json_mode:
            print(json.dumps(error_envelope(e), indent=2))
        else:
            error(f"Error: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        print(
            f"\n{dimmed('Operation cancelled')}",
            file=sys.stderr if json_mode else sys.stdout,
        )
        sys.exit(130)


def _use_native_tls() -> None:
    """Route TLS trust decisions through the OS-native verifier.

    Claude's token endpoint (``platform.claude.com``) serves a Let's Encrypt
    chain. Python's stdlib ``ssl`` uses OpenSSL, which on Windows loads the
    system cert store as a flat set and matches CA certs by *subject name*, so a
    stale, expired duplicate of an intermediate (e.g. an old ``ISRG Root X2``
    left in the user's store) can shadow the valid path and fail verification
    with "certificate has expired" even though the served chain is valid — which
    silently breaks inactive-account token refresh. The OS-native verifiers
    (SChannel on Windows, SecureTransport on macOS) build the chain correctly
    and don't trip on the expired duplicate — the same reason Claude Code (Node,
    with its own bundled roots) is unaffected. ``truststore`` delegates to them.

    Best-effort: on any failure fall back to stdlib ``ssl`` rather than block
    the CLI over a TLS-trust nicety, but say so: a root an administrator added
    to the OS store (a corporate proxy's CA) may not be trusted by the fallback.
    """
    try:
        import truststore

        truststore.inject_into_ssl()
    except Exception as e:
        logging.getLogger("ccswap").warning(
            "The system's certificate store cannot be used (%s: %s). Using "
            "Python's own certificate check instead, which may reject a "
            "certificate authority trusted only by the system.",
            type(e).__name__,
            e,
        )


def _menubar_service(args) -> int:
    """Handle ``menubar --install-service|--uninstall-service|--service-status``.

    Split out of the dispatch chain because these three share one import and
    one output shape, and because the menu bar branch below them is a
    non-returning call — folding the service paths inline would leave the
    reader tracing which branches fall through to launching the app.
    """
    from ccswap import launch_agent

    if args.install_service:
        # Installing a service for a menu bar that this interpreter cannot draw
        # is the worst version of the bug: it survives reboots and shows
        # nothing. Say so here too, not only when the menu bar is launched.
        from ccswap.menubar import framework_build_warning

        unsupported = framework_build_warning()
        result = launch_agent.install()
        print(f"Menu bar service installed ({result['label']}).")
        print(f"  plist: {result['plist']}")
        print(f"  logs:  {result['stderr_log']}")
        print(
            dimmed(
                "It starts at login from now on. `ccswap upgrade` restarts it "
                "on the new build."
            )
        )
        if unsupported:
            # The interpreter warning needs a reinstall after the fix, so say so.
            warning(
                unsupported + "\n  Then run: ccswap menubar --install-service",
                file=sys.stderr,
            )
        return 0

    if args.uninstall_service:
        result = launch_agent.uninstall()
        if result["was_loaded"] or result["removed_plist"]:
            print("Menu bar service removed.")
        else:
            print("Menu bar service was not installed.")
        return 0

    return _print_service_status(launch_agent.status(), "Menu bar", "menubar --install-service")


def _auto_service(args) -> int:
    """Handle ``auto --install-service|--uninstall-service|--service-status``."""
    from ccswap import launch_agent

    label = launch_agent.AUTO_LABEL
    if args.install_service:
        result = launch_agent.install(label=label)
        print(f"Auto-switch service installed ({result['label']}).")
        print(f"  plist: {result['plist']}")
        print(f"  logs:  {result['stdout_log']}")
        print(
            dimmed(
                "It starts at login from now on. `ccswap upgrade` restarts it "
                "on the new build."
            )
        )
        if launch_agent.is_loaded():
            # The menu bar's Auto-switch toggle runs an engine of its own.
            warning(
                "The menu bar service is also installed. If its Auto-switch "
                "toggle is on, turn it off so only one engine is polling.",
                file=sys.stderr,
            )
        return 0

    if args.uninstall_service:
        result = launch_agent.uninstall(label=label)
        if result["was_loaded"] or result["removed_plist"]:
            print("Auto-switch service removed.")
        else:
            print("Auto-switch service was not installed.")
        return 0

    return _print_service_status(launch_agent.status(label=label), "Auto-switch", "auto --install-service")


def _print_service_status(result: dict, name: str, install_cmd: str) -> int:
    if not result["installed"] and not result["loaded"]:
        print(f"{name} service is not installed.")
        print(dimmed(f"Install it with: ccswap {install_cmd}"))
        return 0
    state = result["state"] or ("loaded" if result["loaded"] else "stopped")
    pid = f" (pid {result['pid']})" if result["pid"] else ""
    print(f"{name} service: {state}{pid}")
    print(f"  plist: {result['plist']}")
    if not result["installed"]:
        print(dimmed("launchd still has it loaded, but the plist is gone."))
    return 0


def main() -> None:
    """Main entry point for the CLI."""
    argv = sys.argv[1:]
    # A prefix works with every subcommand without consuming options forwarded to a child.
    if argv and argv[0] in ("--remaining", "--used"):
        mode = QuotaDirection.REMAINING if argv[0] == "--remaining" else QuotaDirection.USED
        token = quota_display_override.set(mode)
        try:
            return _main(argv[1:])
        finally:
            quota_display_override.reset(token)
    return _main(argv)


# Commands that finish a pending Codex reload themselves (switch, the auto
# engines, the TUI), or that run often enough (hooks) to stay lean.
_NO_CODEX_RELOAD_RETRY = frozenset(
    {"auto", "guard", "hub", "keeper", "tui", "--tui", "watch", "--watch", "--no-mouse"}
)


def _finish_pending_codex_reload(argv: list[str]) -> None:
    """Make sure something is waiting to restart Codex's background server if
    an earlier switch had to skip it (a Codex session was running).

    The switch started a detached process for that; any command starts it again
    in case it is gone (a reboot, say). Costs one file check when nothing is
    pending; never raises.
    """
    try:
        # Options such as --debug may come before the verb.
        head = [*argv[:1], *[arg for arg in argv[1:] if not arg.startswith("-")][:1]]
        if not argv or argv[0] in _NO_CODEX_RELOAD_RETRY or head in (
            ["codex", "switch"], ["codex", "auto"], ["codex", "resume"],
        ):
            return  # bare `ccswap` opens the TUI, which retries on its own
        from ccswap.codex_daemon import PENDING_FILENAME

        backup = paths.get_backup_root()
        if not (backup / PENDING_FILENAME).exists():
            return
        _spawn_codex_reload_retry()
    except Exception:
        pass  # a convenience; never block the command on it


def _spawn_codex_reload_retry() -> None:
    from ccswap.codex import get_codex_home
    from ccswap.codex_daemon import spawn_watcher

    spawn_watcher(get_codex_home(), paths.get_backup_root())


def _main(argv: list[str]) -> None:
    # Claude Code's statusLine command: local reads only, so it runs before
    # TLS setup, theme probing, and anything else that could print or block.
    if argv[:1] == ["statusline"]:
        from ccswap.statusline import main as statusline_main

        sys.exit(statusline_main())
    force_utf8_output()
    _use_native_tls()
    try:
        from ccswap.appearance import cli_should_probe, cli_theme
        # `run` execs a child that takes over the terminal, and `--json`
        # must stay machine-readable — never probe (and emit the OSC query)
        # in either case.
        probe = cli_should_probe(argv, colors_enabled=printer.colors_enabled())
        name = cli_theme(load_ui_settings(paths.get_backup_root()).theme, colors=probe)
        printer.set_theme(name)
    except Exception:
        pass  # theme is cosmetic; never block the CLI on it

    from ccswap import providers as registry
    from ccswap import telemetry

    telemetry.ask_in_terminal(paths.get_backup_root(), argv)
    telemetry.track_command(paths.get_backup_root(), argv)
    _finish_pending_codex_reload(argv)

    # `ccswap claude <verb>` is the explicit spelling of the bare Claude
    # commands; `list` is pinned to Claude since bare `list` covers every provider.
    if argv and argv[0] == "claude":
        argv = argv[1:]
        if argv[:1] == ["list"] and not any(a.startswith("--provider") for a in argv):
            argv = [*argv, "--provider", "claude"]
    elif argv and argv[0] in registry.PROVIDERS:
        _provider_command(registry.get(argv[0]), argv[1:])
        return

    if argv and argv[0] in ("rc", "remote-control"):
        _rc_command(argv[0], argv[1:])
        return  # only reachable in tests where exec/exit is mocked
    # Verbs with their own parser.
    commands = {
        "run": _run_command,
        "auto": _auto_command,
        "hub": _hub_command,
        "keeper": _keeper_command,
        "fleet": _fleet_command,
        "guard": _guard_command,
        "burn": _burn_command,
        "config": _config_command,
        "history": _history_command,
        "map": _map_command,
        "unmap": _unmap_command,
        "unclaimed": _unclaimed_command,
        "alias": _alias_command,
        "standby": _standby_command,
        "swap": _swap_command,
        "move": _move_command,
    }
    if argv and argv[0] in commands:
        commands[argv[0]](argv[1:])
        return

    # Bare `cswap` in an interactive terminal opens the TUI dashboard (like
    # lazygit/k9s). TTY-gated on both ends so scripts and pipes keep getting
    # the usage error, and `cswap tui` stays the explicit spelling.
    if argv[:1] == ["--no-mouse"] and len(argv) > 1:
        argv = [*argv[1:], "--no-mouse"]  # so `--no-mouse watch` still finds its verb
    if (not argv or argv == ["--no-mouse"]) and sys.stdout.isatty() and sys.stdin.isatty():
        argv = ["--tui", *argv]

    # Memorable subcommands (`ccswap switch <email>`, `cswap list`, `cswap help`, ...)
    # are rewritten to the equivalent flags so the original `--flag` interface
    # keeps working unchanged.
    argv = _translate_subcommand(argv)

    parser = argparse.ArgumentParser(
        prog=_prog_name(),
        usage="%(prog)s [--remaining | --used] <command> [args] [options]",
        description="""Multi-Account Switcher for Claude Code, Codex and Antigravity

Commands:
  %(prog)s help                       show this help
  %(prog)s list                       list managed accounts
  %(prog)s status                     show current account
  %(prog)s switch                     rotate to the next account
  %(prog)s switch <num|email>         switch to a specific account
  %(prog)s add                        add the current account
  %(prog)s add-token [TOKEN|-]        register a setup-token or API key
  %(prog)s remove <num|email>         remove an account
  %(prog)s login                      sign in to an account and save it, without switching
  %(prog)s relogin <num|email>        renew a saved account's login without switching
  %(prog)s disable <num|email>        hold an account out of auto-rotation
  %(prog)s enable <num|email>         return a disabled account to rotation
  %(prog)s standby <num|email>        use an account only when no regular one qualifies
  %(prog)s standby <num|email> --unset  make it a regular account again
  %(prog)s standby                    list standby accounts
  %(prog)s run <num|email> [-- ...]   run as an account, this terminal only
  %(prog)s run                        run the current dir's mapped account
  %(prog)s rc <num|email> [name]      Remote Control as an account
  %(prog)s map <num|email> [path]     map a directory to an account
  %(prog)s map 4,1 [path]             prefer 4, fall back to 1 (--add appends)
  %(prog)s map                        list directory mappings
  %(prog)s unmap [path]               remove a directory mapping
  %(prog)s alias <num|email> <name>   set a short alias for an account
  %(prog)s alias <num|email> --unset  remove an account's alias
  %(prog)s alias                      list all aliases
  %(prog)s swap <a> <b>               exchange two accounts' slot numbers
  %(prog)s move <a> <slot>            assign an account to a slot (swaps if taken)
  %(prog)s codex <command>            manage Codex CLI accounts
  %(prog)s agy <command>              manage Antigravity accounts
  %(prog)s grok <command>             manage Grok CLI accounts
  %(prog)s auto                       auto-switch when nearing rate limits
  %(prog)s burn [status|sync|...]     rank expiring peers and sync T3 default model
  %(prog)s fleet audit [--hosts ...]  audit T3 repo coverage and load across hosts
  %(prog)s hub install | serve | key  serve usage to T3 Code as a CLIProxyAPI hub
  %(prog)s guard serve | install      block paid extra usage via a loopback proxy
  %(prog)s guard status               show whether the guard proxy is up
  %(prog)s config [set KEY VALUE]     show or change settings (settings.json)
  %(prog)s history [--days N]         weekly usage over time and when it runs out
  %(prog)s unclaimed [--purge ID]     list or drop stashed credential entries
  %(prog)s export <path>              export accounts
  %(prog)s import <path>              import accounts
  %(prog)s import-usage <path>        adopt usage another machine read (list --json)
  %(prog)s tui [--auto]               interactive dashboard (--auto: auto-switch view, LIVE)
  %(prog)s watch                      dashboard, opened on the live watch page
  %(prog)s menubar                    macOS menu bar app
  %(prog)s menubar --install-service  keep the menu bar running via launchd
  %(prog)s auto --install-service     keep auto-switch running via launchd
  %(prog)s upgrade                    self-upgrade to latest
  %(prog)s purge                      remove all ccswap data

Aliases: ls=list  rm=remove  update=upgrade""",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Display quota for one invocation:
  %(prog)s --remaining watch                # show quota left
  %(prog)s --used list                      # show quota used

Flags combine with subcommands:
  %(prog)s switch --strategy best           # pick the account with most quota left
  %(prog)s switch --strategy next-available # rotate, skipping rate-limited accounts
  %(prog)s switch --strategy consume-first  # use the soonest-resetting weekly quota first
  %(prog)s switch user@example.com
  %(prog)s list --token-status
  %(prog)s list --usable-first               # who can be used now, then who frees up next
  %(prog)s list --json
  %(prog)s import-usage usage.json --hold 600  # adopt another machine's list --json
  %(prog)s add --slot 3                      # add to a specific slot
  %(prog)s add-token sk-ant-oat01-... --email me@example.com
  %(prog)s run 2 -- --resume                 # forward args after '--' to claude
  %(prog)s rc 2 laptop                       # Remote Control as account 2, session named laptop
  %(prog)s auto --once                       # single auto-switch tick (cron-friendly)
  %(prog)s config set autoswitch.threshold 80
  %(prog)s codex switch 2                    # switch the file-backed Codex login
  %(prog)s codex switch --strategy best      # pick Codex quota headroom

The original flag spellings (%(prog)s --switch, %(prog)s --list, ...) keep working.
        """,
    )

    # Version and debug flags (outside mutually exclusive group)
    parser.add_argument(
        "--version",
        action=_LazyVersionAction,
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable debug logging",
    )
    parser.add_argument(
        "--token-status",
        action="store_true",
        help="Show source-labelled OAuth token diagnostics (use with 'list')",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help=(
            "Emit machine-readable JSON to stdout (use with 'list', 'status', "
            "or 'switch'). See docs/json.md."
        ),
    )
    parser.add_argument(
        "--provider",
        choices=[*registry.PROVIDERS, "all"],
        default="all",
        metavar="{" + ",".join([*registry.PROVIDERS, "all"]) + "}",
        help=(
            "Which provider 'list' covers. 'all' (default) merges every "
            "registered provider; naming one restricts to it. In --json mode a "
            "single provider emits that provider's bare payload; 'all' nests "
            "them under each provider's key."
        ),
    )
    parser.add_argument(
        "--sort",
        choices=["reset", "5h", "7d"],
        help=(
            "With 'list': order each provider's accounts by their next reset, "
            "soonest first. 'reset' takes the soonest of the 5h and weekly "
            "resets; '5h' or '7d' uses only that window."
        ),
    )
    parser.add_argument(
        "--usable-first",
        action="store_true",
        help=(
            "With 'list': accounts usable now first, then those at a limit by "
            "when it resets, then those with no reading"
        ),
    )
    parser.add_argument(
        "--strategy",
        choices=["best", "next-available", "consume-first"],
        metavar="{best,next-available,consume-first}",
        help=(
            "With bare 'switch': pick the target by remaining 5h/7d quota. "
            "'best' jumps to the account with the most headroom; "
            "'next-available' rotates to the next account, skipping any at their limit; "
            "'consume-first' jumps to the account with headroom whose weekly "
            "window resets soonest, so no quota is lost at a reset"
        ),
    )
    parser.add_argument(
        "--model",
        metavar="NAMES",
        help=(
            "With 'switch --strategy': also count these models' per-model "
            "weekly limits when comparing accounts (comma-separated display "
            "names, or 'all'). Defaults to the autoswitch.model setting"
        ),
    )
    parser.add_argument(
        "--slot",
        type=int,
        metavar="NUM",
        help="Specify slot number when adding account (use with 'add' or 'add-token')",
    )
    parser.add_argument(
        "--email",
        metavar="EMAIL",
        help=(
            "Email address for the account. Optional with 'add-token'; "
            "defaults to setup-token-{slot}@token.local (or "
            "api-key-{slot}@token.local for API keys) since these tokens "
            "carry no real email metadata."
        ),
    )
    parser.add_argument(
        "--account",
        metavar="NUM|EMAIL",
        help="Limit export to one account (use with 'export')",
    )
    parser.add_argument(
        "--alias",
        metavar="NAME",
        help="Set a short display alias for the account (use with 'add' or 'login')",
    )
    parser.add_argument(
        "--browser",
        action="store_true",
        help=(
            "With 'login': let Claude Code open the default browser, which "
            "signs in the account that browser already holds"
        ),
    )
    parser.add_argument(
        "--no-mouse",
        action="store_true",
        help=(
            "with the TUI (tui, watch, or bare ccswap): turn off mouse capture "
            "so the terminal can select text"
        ),
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "Overwrite existing accounts during import; with 'switch <num|email>', "
            "activate the stored credentials without backing up the current "
            "login first"
        ),
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help="Include full ~/.claude.json in export (default: oauthAccount only)",
    )
    parser.add_argument(
        "--hold",
        type=float,
        metavar="SECONDS",
        help=(
            "With 'import-usage': keep this machine from fetching the "
            "imported accounts for this many seconds (0 lifts an earlier hold)"
        ),
    )
    parser.add_argument(
        "--classic",
        action="store_true",
        help="With 'menubar': use the classic text menu for this run instead of the popover",
    )
    parser.add_argument(
        "--install-service",
        action="store_true",
        help=(
            "With 'menubar': install a launchd LaunchAgent so the menu bar "
            "starts at login and restarts on crash (macOS)"
        ),
    )
    parser.add_argument(
        "--uninstall-service",
        action="store_true",
        help="With 'menubar': stop the LaunchAgent and remove its plist (macOS)",
    )
    parser.add_argument(
        "--service-status",
        action="store_true",
        help=(
            "With 'menubar': report whether the LaunchAgent is installed "
            "and running"
        ),
    )

    # Legacy `--flag` interface. Still fully supported (bare subcommands rewrite
    # into these, see _translate_subcommand), but hidden from --help so the
    # subcommands shown in the description are the one documented interface.
    # The group is not `required` because the "no command" case is handled
    # explicitly below (a required group with every member suppressed prints a
    # broken empty-list error).
    group = parser.add_mutually_exclusive_group(required=False)
    group.add_argument(
        "--add-account",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--remove-account",
        metavar="NUM|EMAIL",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--disable-account",
        metavar="NUM|EMAIL",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--enable-account",
        metavar="NUM|EMAIL",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--relogin-account",
        metavar="NUM|EMAIL",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--login",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--list",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--switch",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--switch-to",
        metavar="NUM|EMAIL",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--status",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--purge",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--export",
        metavar="PATH",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--import",
        dest="import_",
        metavar="PATH",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--import-usage",
        metavar="PATH",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--tui",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    # `ccswap tui --auto`. Not in the mutually-exclusive group: it modifies --tui.
    parser.add_argument(
        "--auto",
        action="store_true",
        dest="tui_auto",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--watch",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--menubar",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--upgrade",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--add-token",
        metavar="TOKEN|-",
        nargs="?",
        const="",
        help=argparse.SUPPRESS,
    )

    args = parser.parse_args(argv)

    # No action selected: emit a clean, subcommand-oriented message rather than
    # the raw argparse "one of the arguments ... is required" (which would list
    # the now-hidden legacy flags). Value actions can be falsy-but-set
    # (--add-token uses const=""), so test those with `is not None`.
    if not (
        args.add_account
        or args.list
        or args.switch
        or args.status
        or args.purge
        or args.tui
        or args.watch
        or args.menubar
        or args.upgrade
        or args.remove_account is not None
        or args.disable_account is not None
        or args.enable_account is not None
        or args.relogin_account is not None
        or args.login
        or args.switch_to is not None
        or args.export is not None
        or args.import_ is not None
        or args.import_usage is not None
        or args.add_token is not None
    ):
        parser.error("no command given — try '%(prog)s help'" % {"prog": _prog_name()})

    # An empty value satisfies the guard above (the option *is* set) but matches
    # no truthiness-tested branch of the dispatch chain below, so cswap would
    # fall out of it and exit 0 having done nothing: `cswap export "$DEST"` with
    # an unset DEST must not look like a completed backup. Rejected here, ahead
    # of the modifier guards, so the error names the empty value instead of
    # blaming an --account/--force/--full that was used correctly. --add-token is
    # exempt: its const="" means "prompt me for the token".
    for subcommand, metavar, value in (
        ("remove", "NUM|EMAIL", args.remove_account),
        ("disable", "NUM|EMAIL", args.disable_account),
        ("enable", "NUM|EMAIL", args.enable_account),
        ("relogin", "NUM|EMAIL", args.relogin_account),
        ("switch", "NUM|EMAIL", args.switch_to),
        ("export", "PATH", args.export),
        ("import", "PATH", args.import_),
        ("import-usage", "PATH", args.import_usage),
    ):
        if value is not None and not value:
            parser.error(f"'{subcommand}' requires a non-empty {metavar}")

    if args.token_status and not args.list:
        parser.error("--token-status can only be used with 'list'")

    if args.provider != "all" and not args.list:
        parser.error("--provider can only be used with 'list'")

    if args.sort and not args.list:
        parser.error("--sort can only be used with 'list'")

    if args.tui_auto and not args.tui:
        parser.error("--auto can only be used with 'tui'")

    if args.usable_first:
        if not args.list:
            parser.error("--usable-first can only be used with 'list'")
        if args.sort:
            parser.error("--usable-first cannot be combined with --sort")
        args.sort = "usable"  # same ordering path as --sort, see poll_policy.usable_sort_key

    if args.token_status and args.provider not in ("claude", "all"):
        parser.error("--token-status applies only to Claude Code")

    if args.json and not (args.list or args.status or args.switch or args.switch_to):
        parser.error("--json can only be used with 'list', 'status', or 'switch'")

    if args.json and args.token_status:
        # Token status is not part of the JSON v1 schema; reject rather than
        # silently ignore it (a future additive field can add it).
        parser.error("--token-status cannot be combined with --json")

    if args.strategy is not None and not args.switch:
        parser.error("--strategy can only be used with bare 'switch'")

    if args.model is not None and args.strategy is None:
        # Meaningless on a direct-target switch or plain rotation — nothing
        # usage-aware reads it there, so reject loudly rather than ignore.
        parser.error(
            "--model can only be used with 'switch --strategy best', "
            "'next-available' or 'consume-first'"
        )

    if args.slot is not None and not (args.add_account or args.add_token is not None):
        parser.error("--slot can only be used with 'add' or 'add-token'")

    if args.email is not None and not (args.add_token is not None or args.login):
        parser.error("--email can only be used with 'add-token' or 'login'")

    if args.account is not None and not args.export:
        parser.error("--account can only be used with 'export'")

    if args.alias is not None and not (args.add_account or args.login):
        parser.error("--alias can only be used with 'add' or 'login'")

    if args.browser and not args.login:
        parser.error("--browser can only be used with 'login'")

    if args.force and not (args.import_ or args.switch_to):
        parser.error("--force can only be used with 'import' or 'switch <num|email>'")

    if args.full and not args.export:
        parser.error("--full can only be used with 'export'")

    if args.hold is not None and args.import_usage is None:
        parser.error("--hold can only be used with 'import-usage'")

    if args.hold is not None and not (math.isfinite(args.hold) and args.hold >= 0):
        parser.error("--hold must be a non-negative number of seconds")

    if (
        args.install_service or args.uninstall_service or args.service_status or args.classic
    ) and not args.menubar:
        parser.error(
            "--classic, --install-service, --uninstall-service and --service-status "
            "can only be used with 'menubar'"
        )

    # Self-upgrade runs before switcher init so we don't touch config/keychain
    # just to upgrade the tool itself.
    if args.upgrade:
        from ccswap.update_check import run_self_upgrade

        try:
            sys.exit(run_self_upgrade())
        except KeyboardInterrupt:
            print(f"\n{dimmed('Upgrade cancelled')}")
            sys.exit(130)

    # Initialize switcher and dispatch under a single error handler so
    # init-time failures (e.g. MigrationError on a backup-dir collision)
    # are presented like every other ClaudeSwitchError: clean stderr line,
    # exit 1, no traceback.
    # JSON-capable commands return a payload; the CLI is the single point that
    # serializes it (so no command writes JSON to stdout itself).
    payload: dict | None = None
    switched_from: str | None = None  # active slot before a switch, for the star prompt
    try:
        switcher = ClaudeAccountSwitcher(
            debug=args.debug, interactive=_person_at_terminal(args)
        )

        # Check for root (unless in container) - POSIX only
        if sys.platform != "win32":
            if os.geteuid() == 0 and not switcher._is_running_in_container():
                error("Error: Do not run this script as root (unless running in a container)")
                sys.exit(1)

        if args.add_account:
            switcher.add_account(slot=args.slot, alias=args.alias)
        elif args.add_token is not None:
            switcher.add_account_from_token(
                token=args.add_token,
                email=args.email,
                slot=args.slot,
            )
        elif args.remove_account:
            switcher.remove_account(args.remove_account)
        elif args.disable_account is not None:
            switcher.set_account_disabled(args.disable_account, True)
        elif args.enable_account is not None:
            switcher.set_account_disabled(args.enable_account, False)
        elif args.relogin_account is not None:
            switcher.relogin_account(args.relogin_account)
        elif args.login:
            switcher.login_account(
                email=args.email, alias=args.alias, open_browser=args.browser
            )
        elif args.list:
            payload = _list_dispatch(switcher, args)
        elif args.switch:
            from ccswap.settings import load_settings, parse_model_names

            # Only the usage-aware strategies read model limits: --model wins;
            # otherwise the persistent autoswitch.model setting applies
            # (announced by switch(), never silently).
            if args.strategy is None:
                models, model_source = (), None
            elif args.model is not None:
                models, model_source = parse_model_names(args.model), "cli"
            else:
                models = parse_model_names(load_settings(switcher.backup_dir).model)
                model_source = "autoswitch.model" if models else None
            switched_from = (switcher._get_sequence_data() or {}).get("activeAccountNumber")
            payload = switcher.switch(
                strategy=args.strategy,
                json_output=args.json,
                models=models,
                model_source=model_source,
            )
            if payload is not None and models:
                payload["models"] = list(models)
                payload["modelSource"] = model_source
        elif args.switch_to:
            switched_from = (switcher._get_sequence_data() or {}).get("activeAccountNumber")
            payload = switcher.switch_to(
                args.switch_to, json_output=args.json, force=args.force
            )
        elif args.status:
            with _sigterm_saves_renewals():
                payload = switcher.status(json_output=args.json)
        elif args.purge:
            switcher.purge()
        elif args.export:
            from ccswap.transfer import export_accounts

            export_accounts(switcher, args.export, account=args.account, full=args.full)
        elif args.import_:
            from ccswap.transfer import import_accounts

            import_accounts(switcher, args.import_, force=args.force)
        elif args.import_usage:
            from ccswap.transfer import import_usage

            import_usage(switcher, args.import_usage, hold_s=args.hold)
        elif args.tui:
            from ccswap.tui import run as tui_run

            sys.exit(tui_run(
                switcher,
                start="auto" if args.tui_auto else "dashboard",
                mouse=not args.no_mouse,
            ))
        elif args.watch:
            from ccswap.tui import run as tui_run

            sys.exit(tui_run(switcher, start="watch", mouse=not args.no_mouse))
        elif args.menubar:
            if sys.platform != "darwin":
                error("The menu bar is only available on macOS.")
                sys.exit(1)
            if args.install_service or args.uninstall_service or args.service_status:
                sys.exit(_menubar_service(args))
            # menubar is import-safe without the extra; a missing rumps
            # surfaces from run() as a ClaudeSwitchError with the install hint.
            from ccswap.menubar import run as menubar_run


            sys.exit(menubar_run(switcher, classic=args.classic))
    except ClaudeSwitchError as e:
        # In JSON mode keep stdout pure JSON: emit the structured error envelope
        # there (exit 1) instead of a red stderr line.
        if args.json:
            print(json.dumps(error_envelope(e), indent=2))
        else:
            error(f"Error: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        # Route the cancellation note to stderr in JSON mode so stdout stays
        # parseable (the guarantee covers completion / handled errors, not Ctrl-C).
        print(
            f"\n{dimmed('Operation cancelled')}",
            file=sys.stderr if args.json else sys.stdout,
        )
        sys.exit(130)

    if args.json and payload is not None:
        print(json.dumps(payload, indent=2))
        # A partial merged list still prints, but a failed provider fails the exit code.
        if args.list and any(p.get("error") for p in payload.get("providers") or ()):
            sys.exit(1)

    if (
        switched_from is not None
        and not args.json
        and load_ui_settings(paths.get_backup_root()).star_prompt
    ):
        from ccswap.star_prompt import maybe_ask

        maybe_ask(switcher, str(switched_from))

    # Passive update notification (never fails). Skipped after --purge so we
    # don't immediately recreate <backup_root>/cache/update_check.json inside
    # the directory we just deleted. Skipped after --upgrade as a safety guard
    # in case the dispatch is later refactored to fall through. Skipped when
    # `updates.check` is false, so no request goes to PyPI at all.
    if (
        not args.purge
        and not args.upgrade
        and not args.json
        and load_update_settings(paths.get_backup_root()).check
    ):
        from ccswap.update_check import ask_to_upgrade, check_for_update

        msg = None if ask_to_upgrade(ccswap.__version__) else check_for_update(ccswap.__version__)
        if msg:
            print(f"\n{muted(msg)}", file=sys.stderr)


if __name__ == "__main__":
    main()
