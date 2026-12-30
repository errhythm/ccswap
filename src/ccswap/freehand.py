"""Manual ChatGPT account selection in one Freehand profile, with no ccswap copies."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass

from ccswap.exceptions import ClaudeSwitchError
from ccswap.json_output import SCHEMA_VERSION, error_envelope

_SCOPE = (
    "Every ChatGPT session in this Freehand profile will use the selected account's plan "
    "and send its existing conversation history, including files and tool results, on the next "
    "request. Wait for running tasks to finish first."
)


class FreehandError(ClaudeSwitchError):
    pass


def _store():
    # Freehand 0.2.2 has a native multi-account store but no selector. Keep its
    # internal storage API version pinned and out of every other command.
    try:
        import freehand
        from freehand.runtime.auth import Store
    except ImportError:
        raise FreehandError('Install the Freehand extra: uv tool install --force "ccswap[freehand]"') from None
    if getattr(freehand, "__version__", None) != "0.2.2":
        raise FreehandError('Unsupported Freehand library. Install "ccswap[freehand]".')
    return Store()


@dataclass(frozen=True)
class _Account:
    number: int
    subject: str
    email: str | None
    status: str

    @property
    def label(self) -> str:
        return f"{self.number}. {self.email or '(no email)'}"


def _accounts(data: dict) -> list[_Account]:
    # Freehand appends registrations and retains them on logout. Keep signed-out
    # rows in place so a logout never silently changes the meaning of a number.
    rows = []
    for number, (subject, account) in enumerate(data["accounts"].items(), 1):
        email = account.get("email")
        if (
            not subject or account.get("subject") != subject
            or (email is not None and (not isinstance(email, str) or not email.isprintable()))
        ):
            raise FreehandError("Unrecognized Freehand account data. Check `freehand status`.")
        status = "ready"
        if not account.get("refresh_token"):
            status = "signed out"
        elif account.get("plan_usage") is not True:
            status = "plan usage not enabled"
        rows.append(_Account(number, subject, email, status))
    return rows


def _select(rows: list[_Account], target: str) -> _Account:
    name = target.strip().casefold()
    found = [row for row in rows if str(row.number) == name or (row.email and row.email.casefold() == name)]
    if not found:
        raise FreehandError("No matching ChatGPT account. Run `ccswap freehand list`.")
    if len(found) > 1:
        raise FreehandError("Several accounts share that email. Choose one by number.")
    if found[0].status != "ready":
        raise FreehandError(f"Account {found[0].number}: {found[0].status}. Run `ccswap freehand login`.")
    return found[0]


def _confirm(action: str) -> None:
    if not (sys.stdin.isatty() and sys.stderr.isatty()):
        raise FreehandError(f"{_SCOPE} Use --yes to confirm without a terminal.")
    print(f"{_SCOPE}\n{action}? [y/N] ", file=sys.stderr, end="", flush=True)
    if sys.stdin.readline().strip().lower() not in ("y", "yes"):
        raise FreehandError("Cancelled. No account changed.")


def _switch(store, target: str, yes: bool) -> tuple[_Account, bool]:
    before = store.load()
    selected = _select(_accounts(before), target)
    if selected.subject == before["active"]:
        return selected, False
    if not yes:
        _confirm(f"Switch to {selected.label}")
    # Do not block a refresh while the user decides. Re-read under Freehand's
    # own refresh lock and save only the selector change, never a stale snapshot.
    with store._locked():
        current = store.load()
        if current["active"] != before["active"] or _select(_accounts(current), target) != selected:
            raise FreehandError("Freehand accounts changed. Check `ccswap freehand list` and try again.")
        current["active"] = selected.subject
        store.save(current)
    return selected, True


def _show(store, args: argparse.Namespace) -> None:
    payload = {"schemaVersion": SCHEMA_VERSION, "provider": "freehand"}
    if args.action == "switch":
        row, switched = _switch(store, args.target, args.yes)
        payload.update(activeAccountNumber=row.number, email=row.email, switched=switched)
        text = f"Active Freehand account: {row.label}. Applies to all ChatGPT sessions in this profile."
    else:
        data = store.load()
        rows = _accounts(data)
        active = next((row for row in rows if row.subject == data["active"]), None)
        payload["activeAccountNumber"] = active.number if active else None
        if args.action == "status":
            payload.update(email=active.email if active else None, status=active.status if active else None)
            text = f"Active: {active.label} ({active.status})" if active else "No active Freehand account."
        else:
            payload["accounts"] = [
                {"number": r.number, "email": r.email, "active": r == active, "status": r.status} for r in rows
            ]
            text = "\n".join(f"{'*' if r == active else ' '} {r.label} ({r.status})" for r in rows)
            text = text or "No saved ChatGPT accounts. Run `ccswap freehand login`."
    print(json.dumps(payload) if args.json else text)


def main(argv: list[str], prog: str = "ccswap") -> int:
    parser = argparse.ArgumentParser(prog=f"{prog} freehand", description=_SCOPE)
    commands = parser.add_subparsers(dest="action", required=True)
    login = commands.add_parser(
        "login", aliases=["add"], help="sign in and activate another account", description=_SCOPE
    )
    login.add_argument("--no-browser", action="store_true", help="print the sign-in link instead of opening it")
    listing = commands.add_parser("list", help="show saved ChatGPT accounts (* marks the active one)")
    status = commands.add_parser("status", help="show the active ChatGPT account")
    switch = commands.add_parser("switch", help="select an account without restarting Freehand", description=_SCOPE)
    switch.add_argument("target", metavar="NUM|EMAIL", help="account number or exact email address")
    for command in (login, switch):
        command.add_argument("-y", "--yes", action="store_true", help="confirm the profile-wide change")
    for command in (listing, status, switch):
        command.add_argument("--json", action="store_true", help="show account metadata as JSON")
    args = parser.parse_args(argv)
    if args.action == "switch" and args.json and not args.yes:
        parser.error("switch --json requires --yes")
    try:
        store = _store()
        if args.action in ("login", "add"):
            if not args.yes:
                _confirm("Sign in and make the new account active")
            from freehand import cli

            return cli.main(["login", "--new-account"] + (["--no-browser"] if args.no_browser else []))
        _show(store, args)
        return 0
    except KeyboardInterrupt:
        return 130
    except (FreehandError, OSError, ValueError, AttributeError, TypeError, KeyError) as exc:
        # Never echo an exception containing a fragment of the account store.
        error = exc if isinstance(exc, FreehandError) else FreehandError("Cannot read or save Freehand account data.")
        if getattr(args, "json", False):
            print(json.dumps(error_envelope(error)))
        else:
            print(f"Freehand: {error}", file=sys.stderr)
        return 1
