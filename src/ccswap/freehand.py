"""Manual ChatGPT account selection in one Freehand profile, with no ccswap copies."""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from ccswap.exceptions import ClaudeSwitchError
from ccswap.json_output import SCHEMA_VERSION, error_envelope
from ccswap.models import AccountSnapshot, AccountsSnapshot
from ccswap.usage_store import UsageEntry

SWITCH_SCOPE = (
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
        raise FreehandError(f"{SWITCH_SCOPE} Use --yes to confirm without a terminal.")
    print(f"{SWITCH_SCOPE}\n{action}? [y/N] ", file=sys.stderr, end="", flush=True)
    if sys.stdin.readline().strip().lower() not in ("y", "yes"):
        raise FreehandError("Cancelled. No account changed.")


def _switch(
    store, target: str, yes: bool, *, shown: AccountsSnapshot | None = None,
) -> tuple[_Account, bool]:
    before = store.load()
    selected = _select(_accounts(before), target)
    if shown is not None:
        expected = next((r for r in shown.accounts if r.number == target), None)
        previous = next((r.account_uuid for r in shown.accounts if r.is_active), None)
        if (
            expected is None or expected.account_uuid != selected.subject
            or expected.email != (selected.email or "") or previous != before["active"]
        ):
            raise FreehandError("Freehand accounts changed. Review the updated list and try again.")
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


@dataclass(frozen=True)
class LocalActivity:
    calls: int = 0
    inputs: int = 0
    outputs: int = 0

    def add(self, calls, inputs, outputs) -> LocalActivity:
        if not all(type(v) is int and v >= 0 for v in (calls, inputs, outputs)):
            return self
        return LocalActivity(self.calls + calls, self.inputs + inputs, self.outputs + outputs)


@dataclass(frozen=True)
class FreehandSnapshot(AccountsSnapshot):
    # Freehand 0.2.2 records totals for a session, not the identity on each call.
    # A conversation can span sign-ins. Never assign these totals to the current one.
    activity: LocalActivity


def _activity(root: Path, now: float) -> LocalActivity:
    """Session totals for recently updated sessions, as in `freehand stats --days 7`.

    Only read meta.json. Don't open prompts, transcripts, journals or other apps' logs.
    """
    total = LocalActivity()
    for path in (root / "sessions").glob("*/.state/meta.json"):
        try:
            if path.is_symlink() or path.stat().st_mtime < now - 7 * 86400:
                continue
            meta = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(meta, dict):
                continue
            total = total.add(meta.get("model_calls", 0), meta.get("input_tokens", 0), meta.get("output_tokens", 0))
        except (OSError, ValueError):
            continue  # a partial, moved or deleted session must not hide the accounts
    return total


class FreehandAccounts:
    """Local registrations only. Never poll a service or publish a second usage cache."""

    def __init__(self) -> None:
        self._cached: tuple[Path, float, LocalActivity] | None = None

    def accounts_snapshot(self, fetch: set[str] | None = None) -> FreehandSnapshot:
        try:
            store = _store()
            data = store.load()
            rows = _accounts(data)
        except (OSError, ValueError, AttributeError, TypeError, KeyError):
            raise FreehandError("Cannot read Freehand accounts. Check `freehand status`.") from None
        accounts = tuple(
            AccountSnapshot(
                number=str(row.number), email=row.email or "", account_uuid=row.subject,
                org_name="", org_uuid="", is_active=row.subject == data["active"],
                kind="oauth", switchable=row.status == "ready",
                usage=UsageEntry(sentinel=None if row.status == "ready" else row.status),
            ) for row in rows
        )
        now = time.time()
        # Account changes should show up on every poll. Activity is slower and can be cached.
        cached = self._cached
        if rows and (not cached or cached[0] != store.root or now - cached[1] >= 30):
            cached = self._cached = (store.root, now, _activity(store.root, now))
        activity = cached[2] if rows and cached else LocalActivity()
        return FreehandSnapshot(next((a.number for a in accounts if a.is_active), None), accounts, now, activity)

    def switch_to(self, identifier: str, *, shown: AccountsSnapshot) -> dict:
        """The TUI confirmed this exact target and active account, not just a slot number."""
        try:
            row, changed = _switch(_store(), identifier, yes=True, shown=shown)
        except (OSError, ValueError, AttributeError, TypeError, KeyError):
            raise FreehandError("Cannot update Freehand accounts. Check `freehand status`.") from None
        return {"switched": changed, "to": {"number": row.number, "email": row.email}}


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
    parser = argparse.ArgumentParser(prog=f"{prog} freehand", description=SWITCH_SCOPE)
    commands = parser.add_subparsers(dest="action", required=True)
    login = commands.add_parser(
        "login", aliases=["add"], help="sign in and activate another account", description=SWITCH_SCOPE
    )
    login.add_argument("--no-browser", action="store_true", help="print the sign-in link instead of opening it")
    listing = commands.add_parser("list", help="show saved ChatGPT accounts (* marks the active one)")
    status = commands.add_parser("status", help="show the active ChatGPT account")
    switch = commands.add_parser("switch", help="select an account without restarting Freehand", description=SWITCH_SCOPE)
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
