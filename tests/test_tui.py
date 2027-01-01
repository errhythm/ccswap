"""Tests for the Textual TUI: data service units + Pilot-driven app tests.

The Pilot tests run the real app headlessly against a ``FakeSwitcher`` that
implements exactly the structured surface the TUI consumes
(``accounts_snapshot``, ``switch_to``/``switch``/``remove_account``/add
flows) — no scraping, no real credentials, no network.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from textual.widgets import ListView

from ccswap.autoswitch import NoSwitchEvent, SwitchEvent
from ccswap.json_output import USAGE_API_KEY, USAGE_TOKEN_EXPIRED
from ccswap.models import AccountSnapshot, AccountsSnapshot, Platform
from ccswap.codex import CodexAccountSwitcher
from ccswap.switcher import ClaudeAccountSwitcher
from ccswap.tui import data as tui_data
from ccswap.usage_store import UsageEntry
from tests.test_switcher import _TWO_ORGS, _managing


@pytest.fixture(autouse=True)
def _no_claude_plugin_list():
    # The Settings menu reads the mod's state through the real `claude` CLI.
    with patch("ccswap.claude_integration.mod_installed", return_value=False):
        yield


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------


def _iso_in(seconds: float) -> str:
    return (
        (datetime.now(timezone.utc) + timedelta(seconds=seconds))
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def make_entry(
    pct5: float | None = 25.0,
    pct7: float | None = 10.0,
    *,
    sentinel: str | None = None,
    age_s: float = 5.0,
    scoped: list[tuple[str, float]] | None = None,
    spend: dict | None = None,
) -> UsageEntry:
    """``pct5``/``pct7`` of None omit that window (e.g. annual plans lack 7d)."""
    if sentinel is not None:
        return UsageEntry(sentinel=sentinel)
    last_good: dict = {}
    if pct5 is not None:
        last_good["five_hour"] = {"pct": pct5, "resets_at": _iso_in(7200)}
    if pct7 is not None:
        last_good["seven_day"] = {"pct": pct7, "resets_at": _iso_in(86400 * 3)}
    if scoped is not None:
        last_good["scoped"] = [
            {"name": name, "pct": pct, "resets_at": _iso_in(86400 * 2)}
            for name, pct in scoped
        ]
    if spend is not None:
        last_good["spend"] = spend
    return UsageEntry(
        last_good=last_good,
        fetched_at=time.time() - age_s,
        age_s=age_s,
    )


def make_account(
    number: int | str,
    *,
    active: bool = False,
    switchable: bool = True,
    kind: str = "oauth",
    entry: UsageEntry | None = None,
    email: str | None = None,
    alias: str = "",
    disabled: bool = False,
    access_token_fp: str | None = None,
) -> AccountSnapshot:
    return AccountSnapshot(
        number=str(number),
        email=email or f"user{number}@example.com",
        org_name="",
        org_uuid="",
        is_active=active,
        kind=kind,
        switchable=switchable,
        usage=entry if entry is not None else make_entry(),
        alias=alias,
        disabled=disabled,
        access_token_fp=access_token_fp,
    )


def make_usage_at(
    fetched_at: float | None,
    pct: float = 25.0,
    *,
    sentinel: str | None = None,
) -> UsageEntry:
    return UsageEntry(
        sentinel=sentinel,
        last_good={"five_hour": {"pct": pct, "resets_at": _iso_in(7200)}},
        fetched_at=fetched_at,
        age_s=(time.time() - fetched_at) if fetched_at is not None else None,
    )


class FakeSwitcher:
    """Structured-surface stand-in for ClaudeAccountSwitcher."""

    def __init__(self, accounts: list[AccountSnapshot], backup_dir: Path):
        self._accounts = list(accounts)
        #: The ``shown`` row each add-token was handed.
        self.shown: list[dict | None] = []
        self.backup_dir = backup_dir
        self.active = next(
            (a.number for a in accounts if a.is_active), None
        )
        self.calls: list[tuple] = []
        self.fetch_sets: list[set[str] | None] = []
        self.plan_refreshes = 0

    # -- read-only ranking: the real switchers' selectors over these rows ---

    def _get_sequence_data(self) -> dict:
        return {
            "sequence": [int(a.number) for a in self._accounts],
            "accounts": {
                a.number: {"email": a.email, "disabled": a.disabled, "standby": a.standby}
                for a in self._accounts
            },
        }

    def _account_is_switchable(self, number: str) -> bool:
        return any(a.number == str(number) and a.switchable for a in self._accounts)

    _disabled_from_data = staticmethod(ClaudeAccountSwitcher._disabled_from_data)
    _standby_from_data = staticmethod(ClaudeAccountSwitcher._standby_from_data)
    _room_below_line = staticmethod(ClaudeAccountSwitcher._room_below_line)
    _other_candidates = ClaudeAccountSwitcher._other_candidates
    _select_with_standby = ClaudeAccountSwitcher._select_with_standby
    _select_regular_first = CodexAccountSwitcher._select_regular_first
    _has_room = CodexAccountSwitcher._has_room

    def _poll_policy_inputs(self) -> tuple[float, tuple[str, ...], tuple[str, ...]]:
        return 90.0, (), ()

    _select_best_switchable = ClaudeAccountSwitcher._select_best_switchable
    _select_consume_first_switchable = ClaudeAccountSwitcher._select_consume_first_switchable
    _strategy_usage = staticmethod(CodexAccountSwitcher._strategy_usage)
    _select_best = CodexAccountSwitcher._select_best
    _select_consume_first = CodexAccountSwitcher._select_consume_first

    # -- surface the TUI consumes ------------------------------------------

    def refresh_subscription_plans(self) -> None:
        self.plan_refreshes += 1

    def accounts_snapshot(self, fetch: set[str] | None = None) -> AccountsSnapshot:
        self.fetch_sets.append(fetch)
        return AccountsSnapshot(
            active_number=self.active,
            accounts=tuple(self._accounts),
            taken_at=time.time(),
        )

    def current_account_number(self) -> str | None:
        return self.active

    def switch_to(
        self, identifier: str, json_output: bool = False, force: bool = False
    ) -> dict:
        self.calls.append(("switch_to", str(identifier)))
        old = self.active
        self.active = str(identifier)
        self._accounts = [
            dataclasses.replace(a, is_active=(a.number == self.active))
            for a in self._accounts
        ]
        return {
            "switched": True,
            "from": {"number": int(old) if old else None, "email": ""},
            "to": {
                "number": int(identifier),
                "email": f"user{identifier}@example.com",
            },
            "reason": "requested",
        }

    def switch(
        self,
        strategy: str | None = None,
        json_output: bool = False,
        models: tuple[str, ...] = (),
        model_source: str | None = None,
    ) -> dict:
        self.calls.append(("switch", strategy))
        self.switch_kwargs = {"models": models, "model_source": model_source}
        return {"switched": False, "from": None, "to": None, "reason": "no-better-target"}

    def remove_account(
        self, identifier: str, assume_yes: bool = False, shown: dict | None = None
    ) -> None:
        self.calls.append(("remove", str(identifier), assume_yes))
        self._accounts = [a for a in self._accounts if a.number != str(identifier)]
        print(f"Removed account {identifier}")

    def set_account_disabled(self, identifier: str, disabled: bool) -> None:
        self.calls.append(("set_disabled", str(identifier), disabled))
        self._accounts = [
            dataclasses.replace(a, disabled=disabled)
            if a.number == str(identifier)
            else a
            for a in self._accounts
        ]
        verb = "Disabled" if disabled else "Enabled"
        print(f"{verb} Account-{identifier}")

    def add_account(self, slot: int | None = None, assume_yes: bool = False) -> None:
        self.calls.append(("add", slot, assume_yes))
        print("Added Account 9: fresh@example.com")

    def add_account_from_token(
        self,
        token: str,
        email: str | None = None,
        slot: int | None = None,
        assume_yes: bool = False,
        shown: dict | None = None,
    ) -> None:
        self.shown.append(shown)
        self.calls.append(("add_token", token, email, slot, assume_yes))
        print(f"Added Account {slot or 9}")

    def set_poll_policy_inputs(
        self,
        threshold: float,
        models: tuple[str, ...],
        account_windows: tuple[str, ...] = ("5h", "7d"),
        gate_thresholds: dict | None = None,
        weekly_caps: str | None = None,
    ) -> None:
        self._poll_inputs_override = (threshold, models, account_windows)
        self._poll_gate_overrides = gate_thresholds

    def clear_poll_policy_inputs(self) -> None:
        self._poll_inputs_override = None


class BlockingSnapshotSwitcher(FakeSwitcher):
    """Fake switcher with independently gated normal/store snapshot lanes."""

    def __init__(
        self,
        normal_account: AccountSnapshot,
        store_account: AccountSnapshot,
        backup_dir: Path,
    ):
        super().__init__([normal_account], backup_dir)
        self.normal_account = normal_account
        self.store_account = store_account
        self.normal_started = threading.Event()
        self.normal_release = threading.Event()
        self.normal_done = threading.Event()
        self.store_started = threading.Event()
        self.store_release = threading.Event()
        self.store_done = threading.Event()
        self.block_store = False

    def accounts_snapshot(self, fetch: set[str] | None = None) -> AccountsSnapshot:
        self.fetch_sets.append(fetch)
        if fetch is None:
            self.normal_started.set()
            assert self.normal_release.wait(timeout=30)
            self.normal_done.set()
            account = self.normal_account
        else:
            self.store_started.set()
            if self.block_store:
                assert self.store_release.wait(timeout=30)
            self.store_done.set()
            account = self.store_account
        return AccountsSnapshot(
            active_number=account.number,
            accounts=(account,),
            taken_at=time.time(),
        )


class ErrorSnapshotSwitcher(FakeSwitcher):
    def accounts_snapshot(self, fetch: set[str] | None = None) -> AccountsSnapshot:
        from ccswap.exceptions import ConfigError

        raise ConfigError("malformed Codex sequence.json")


class BlockingErrorSnapshotSwitcher(ErrorSnapshotSwitcher):
    def __init__(self, accounts: list[AccountSnapshot], backup_dir: Path):
        super().__init__(accounts, backup_dir)
        self.started = threading.Event()
        self.release = threading.Event()

    def accounts_snapshot(self, fetch: set[str] | None = None) -> AccountsSnapshot:
        self.started.set()
        assert self.release.wait(timeout=30)
        return super().accounts_snapshot(fetch)


class BlockingActionSwitcher(FakeSwitcher):
    def __init__(self, accounts: list[AccountSnapshot], backup_dir: Path):
        super().__init__(accounts, backup_dir)
        self.switch_started = threading.Event()
        self.switch_release = threading.Event()

    def switch_to(
        self, identifier: str, json_output: bool = False, force: bool = False
    ) -> dict:
        self.switch_started.set()
        self.switch_release.wait(timeout=2)
        return super().switch_to(identifier, json_output=json_output, force=force)


class RealRosterSwitcher(FakeSwitcher):
    """The dashboard's snapshot and remove over a real account list."""

    def __init__(self, real: ClaudeAccountSwitcher, backup_dir: Path):
        super().__init__([], backup_dir)
        self.real = real

    def rows(self) -> dict:
        return self.real._get_sequence_data()["accounts"]

    def accounts_snapshot(self, fetch: set[str] | None = None) -> AccountsSnapshot:
        self._accounts = [
            dataclasses.replace(
                make_account(int(num), email=row["email"]),
                org_name=row["organizationName"],
                org_uuid=row["organizationUuid"],
            )
            for num, row in sorted(self.rows().items())
        ]
        return super().accounts_snapshot(fetch)

    def remove_account(self, identifier: str, assume_yes: bool = False, **shown) -> None:
        self.real.remove_account(identifier, assume_yes, **shown)


def make_app(
    fake: FakeSwitcher,
    codex: FakeSwitcher | None = None,
    *,
    start: str = "dashboard",
    detected: str | None = None,
    manual_poll: bool = False,
):
    from ccswap.tui.app import CswapApp

    # Existing Claude-focused Pilot tests should not instantiate the real
    # Codex switcher (and thereby consult real credentials). Combined-view
    # tests inject the provider fake they need explicitly.
    app = CswapApp(
        fake,
        codex_switcher=codex or FakeSwitcher([], fake.backup_dir),
        agy_switcher=FakeSwitcher([], fake.backup_dir),
        start=start,
        detected=detected,
    )
    if manual_poll:
        # Keep the periodic poll out of tests that drive refreshes explicitly.
        app.POLL_INTERVAL_S = 3600
    return app


def card(acc, width, *, now=None, palette=None, mask=False, show_tag=True,
         threshold_for=None, narrow=False, provider="claude"):
    """The full account text (``overview.account_block``), tag shown by default."""
    from ccswap.tui import overview
    from ccswap.tui.theme import Palette

    return overview.account_block(
        acc, provider, width=width, now=time.time() if now is None else now,
        palette=palette or Palette.DARK, mask=mask, show_tag=show_tag,
        threshold_for=threshold_for, narrow=narrow,
    )


def mini(acc, now, *, palette=None, mask=False, show_tag=True, width=200, provider="claude"):
    """The one-line account text (``overview.compact_block``)."""
    from ccswap.tui import overview
    from ccswap.tui.theme import Palette

    return overview.compact_block(
        acc, provider, width=width, now=now, palette=palette or Palette.DARK,
        mask=mask, show_tag=show_tag,
    )


def snap_of(app, provider: str = "claude") -> AccountsSnapshot | None:
    return app.snapshots[provider]


async def settle(pilot, *, group: str | None = None) -> None:
    """Let thread workers finish and their UI updates apply.

    The (fake) auto engine worker deliberately runs until its screen stops
    it, so waiting on it would block; wait on everything else.
    """
    app = pilot.app
    pending = [
        worker
        for worker in app.workers
        if worker.group != "engine" and (group is None or worker.group == group)
    ]
    if pending:
        await app.workers.wait_for_complete(pending)
    await pilot.pause()
    await pilot.pause()


async def wait_event(event: threading.Event, timeout: float = 10.0) -> None:
    assert await asyncio.to_thread(event.wait, timeout)


def footer_labels(screen) -> list[str]:
    from textual.widgets._footer import FooterKey

    return [key.description for key in screen.query(FooterKey)]


def setting_values(screen) -> dict[str, str]:
    """Settings rows by action id: the value each row shows."""
    from ccswap.tui.settings_screen import SettingRow

    return {row.action_id: row.value for row in screen.query(SettingRow)}


async def setting_step(pilot, action_id: str, key: str = "right") -> None:
    """Settings: highlight a row, Enter to edit, step it once, Enter to keep."""
    await menu_select(pilot, action_id)  # highlight + Enter: edit mode
    await pilot.press(key, "enter")
    await pilot.pause()


async def until(pilot, condition) -> None:
    """Wait for ``condition``: on a slow runner a pause can end before the app is done."""
    deadline = time.monotonic() + 10.0
    while not condition():
        assert time.monotonic() < deadline, "the condition did not come true"
        await pilot.pause(0.02)


async def footer_after(pilot) -> list[str]:
    """Footer labels once the footer has recomposed (slow on Windows CI)."""
    for _ in range(50):
        await pilot.pause()
        labels = footer_labels(pilot.app.screen)
        if labels:
            return labels
    return []


async def menu_select(pilot, action_id: str) -> None:
    """Drive the dashboard menu: highlight the entry by id, press Enter."""
    from textual.widgets import ListView

    from ccswap.tui.widgets import MenuItem

    menu = pilot.app.screen.query_one("#menu", ListView)
    items = list(menu.query(MenuItem))
    menu.index = next(
        i for i, item in enumerate(items) if item.action_id == action_id
    )
    await pilot.pause()
    await pilot.press("enter")
    await pilot.pause()


# ---------------------------------------------------------------------------
# Data service units (sync)
# ---------------------------------------------------------------------------


class TestFormatting:
    def test_format_duration(self):
        assert tui_data.format_duration(42) == "42s"
        assert tui_data.format_duration(180) == "3m"
        assert tui_data.format_duration(7980) == "2h 13m"
        assert tui_data.format_duration(3600 * 26) == "1d 2h"

    def test_format_age_fresh_is_silent(self):
        # Ages inside the serve TTL are the polling cadence at work, not
        # staleness worth flagging.
        assert tui_data.format_age(3.0) is None
        assert tui_data.format_age(120) is None
        assert tui_data.format_age(None) is None
        assert tui_data.format_age(400) == "· 6m ago"

    def test_sentinel_labels_match_cswap_list(self):
        # The TUI must describe sentinel states with the exact wording `cswap
        # list` prints — owned-and-expired means Claude Code refreshes the
        # active account, not that the user must re-login.
        assert (
            tui_data.sentinel_label(USAGE_TOKEN_EXPIRED)
            == "token expired — refresh deferred this pass; retries automatically"
        )
        from ccswap.switcher import SENTINEL_NOTES

        for sentinel, note in SENTINEL_NOTES.items():
            assert tui_data.sentinel_label(sentinel) == note
        assert tui_data.sentinel_label("unknown state") == "unknown state"

    def test_sentinel_card_shows_last_seen_like_cswap_list(self):
        # A sentinel is a live overlay — the entry can still carry the last
        # good measurement, and `cswap list` prints it as a "last seen" line.
        # The card must too (except for API-key accounts, which have no quota).

        entry = UsageEntry(
            sentinel=USAGE_TOKEN_EXPIRED,
            last_good={"five_hour": {"pct": 53.0}},
            fetched_at=time.time() - 720,
            age_s=720.0,
        )
        full = card(make_account(1, active=True, entry=entry), 80).plain
        assert "token expired — refresh deferred this pass; retries automatically" in full
        assert "last seen 53% ·" in full

        no_history = card(
            make_account(1, entry=UsageEntry(sentinel=USAGE_TOKEN_EXPIRED)), 80
        ).plain
        assert "last seen" not in no_history

        api_key = card(
            make_account(
                1,
                kind="api_key",
                entry=dataclasses.replace(entry, sentinel=USAGE_API_KEY),
            ),
            80,
        ).plain
        assert "last seen" not in api_key

    def test_account_card_uses_light_palette_when_passed(self):
        from ccswap.tui.theme import ACCENT_LIGHT, CSWAP_LIGHT, Palette

        acc = make_account(1, active=True, entry=make_entry(pct5=95.0))
        text = card(acc, 100, palette=Palette.from_theme(CSWAP_LIGHT))
        styles = {str(span.style) for span in text.spans}
        assert any(ACCENT_LIGHT in s for s in styles)  # active marker uses light accent

    def test_mask_email_keeps_accounts_distinguishable(self):
        assert tui_data.mask_email("alice@acme.com") == "a•••e@a•••.com"
        assert tui_data.mask_email("user1@example.com") == "u•••1@e•••.com"
        assert tui_data.mask_email("user2@example.com") == "u•••2@e•••.com"
        assert tui_data.mask_email("ab@x.com") == "a•@•.com"
        assert tui_data.mask_email("a@x.io") == "•@•.io"
        assert tui_data.mask_email("bob@acme.co.uk") == "b•b@a•••.co.uk"
        assert "secret" not in tui_data.mask_emails_in_text(
            "Account-2 (secret@example.com) quarantined"
        )

    def test_present_tag_leaves_generic_labels(self):
        assert tui_data.present_tag("personal", mask=True) == "personal"
        assert tui_data.present_tag("Codex Team", mask=True) == "Codex Team"
        assert tui_data.present_tag("Acme Corp", mask=True) == "A••• C•••"
        assert tui_data.present_alias("dev", mask=True) == "dev"
        assert tui_data.present_alias("me@work.com", mask=True) == "m•@w•••.com"

    def test_account_card_masks_email_and_org_but_keeps_alias(self):

        acc = dataclasses.replace(
            make_account(1, active=True, alias="dev", email="alice@acme.com"),
            org_name="Acme Corp",
        )
        plain = card(acc, 100, mask=True).plain
        assert "alice@acme.com" not in plain
        assert "Acme Corp" not in plain
        assert "dev (a•••e@a•••.com)" in plain
        assert "[A••• C•••]" in plain
        one = mini(acc, time.time(), mask=True).plain
        assert "alice@acme.com" not in one
        assert "dev (a•••e@a•••.com)" in one

        plan = dataclasses.replace(
            make_account(2, email="a@b.co"), org_name="Codex Team"
        )
        plan_plain = card(plan, 80, mask=True).plain
        assert "[Codex Team]" in plan_plain
        assert "a@b.co" not in plan_plain

    def test_window_helpers(self):
        entry = make_entry(pct5=47.0)
        assert tui_data.window_pct(entry.last_good, "five_hour") == 47.0
        assert tui_data.window_pct(None, "five_hour") is None
        text = tui_data.window_reset_text(entry.last_good, "five_hour", time.time())
        assert text is not None and text.startswith("resets ")
        assert tui_data.window_reset_text(None, "five_hour", time.time()) is None

    def test_reset_clock(self):
        # Same-day reset → bare HH:MM; a reset days out carries its date.
        now = time.time()
        entry = make_entry()  # 5h resets in 2h, 7d in 3d
        clock5 = tui_data.reset_clock(entry.last_good["five_hour"], now)
        assert clock5 is not None and clock5.count(":") == 1
        clock7 = tui_data.reset_clock(entry.last_good["seven_day"], now)
        import calendar

        months = list(calendar.month_abbr)[1:]
        assert clock7 is not None and any(m in clock7 for m in months)

    def test_reset_clock_unknown_or_elapsed_is_none(self):
        now = time.time()
        assert tui_data.reset_clock(None, now) is None
        assert tui_data.reset_clock({"pct": 5.0}, now) is None
        assert tui_data.reset_clock({"resets_at": "garbage"}, now) is None
        # elapsed reset: the row says "resets now" — no clock to show
        elapsed = {"resets_at": _iso_in(-60)}
        assert tui_data.reset_clock(elapsed, now) is None
        assert tui_data.reset_text(elapsed, now) == "resets now"


class TestSnapshotSource:
    def _source(self, tmp_path: Path, accounts=None):
        fake = FakeSwitcher(
            accounts
            or [make_account(1, active=True), make_account(2)],
            tmp_path,
        )
        return fake, tui_data.SnapshotSource(fake)

    def test_every_pass_is_store_governed(self, tmp_path):
        # Pacing lives in the usage store (poll plans + freshness + atomic
        # reservation), so every take is the same on-demand pass `cswap list`
        # runs — including the user's explicit refresh, which cannot bypass
        # the store's per-account cadence.
        fake, source = self._source(tmp_path)
        source.take()
        source.take()
        source.take(full=True)
        assert fake.fetch_sets == [None, None, None]

    def test_a_restored_older_reading_re_ranks_the_use_plans(self, tmp_path):
        newer = make_account(1, active=True, entry=make_usage_at(200.0))
        older = dataclasses.replace(
            make_account(1, active=True, entry=make_usage_at(100.0)),
            use_plan={"state": "use-now", "until": None, "unused_pct": None, "why": None},
        )
        fake, source = self._source(tmp_path, [newer])
        ranked = []
        fake.snapshot_use_plans = lambda accounts: ranked.append(accounts) or {
            "1": {"state": "waiting", "until": None, "unused_pct": None, "why": "5h at 95%"}}
        source.take()
        assert ranked == []  # nothing replaced, the snapshot's own plans stand
        fake._accounts = [older]
        acc = source.take().accounts[0]
        assert acc.usage.fetched_at == 200.0 and acc.use_plan["state"] == "waiting"
        assert ranked and ranked[0][0].usage.fetched_at == 200.0

    def test_a_pass_is_due_only_for_something_new(self, tmp_path):
        fake, source = self._source(tmp_path)
        source.take()
        assert source.due()  # a switcher that cannot tell is asked every time
        fake.stamp, fake.due_at = 1, time.time() + 3600
        fake.snapshot_stamp = lambda: fake.stamp
        fake.snapshot_due_at = lambda snapshot, *, store_only: fake.due_at
        source.take(store_only=True)
        assert not source.due(store_only=True)
        assert source.due()  # that pass was not allowed to fetch
        source.take()
        assert not source.due()
        fake.stamp = 2
        assert source.due()
        source.take()
        assert not source.due()
        fake.due_at = time.time() - 1
        assert source.due()

    def test_in_the_background_only_half_an_hour_counts(self, tmp_path, monkeypatch):
        from ccswap import snapshot_source

        fake, source = self._source(tmp_path)
        assert source.due(background=True)  # never read yet
        fake.stamp = 1
        fake.snapshot_stamp = lambda: fake.stamp
        fake.snapshot_due_at = lambda snapshot, *, store_only: 0.0
        source.take()
        assert source.due() and not source.due(background=True)
        fake.stamp = 2
        assert source.due() and not source.due(background=True)
        real = time.time
        monkeypatch.setattr(
            time, "time", lambda: real() + snapshot_source.BACKGROUND_REFRESH_S + 1)
        assert source.due(background=True)

    def test_a_write_during_the_pass_makes_the_next_one_due(self, tmp_path):
        fake, source = self._source(tmp_path)
        fake.stamp = 1
        fake.snapshot_stamp = lambda: fake.stamp
        fake.snapshot_due_at = lambda snapshot, *, store_only: time.time() + 3600
        read = fake.accounts_snapshot

        def written_meanwhile(fetch=None):
            snap = read(fetch)
            fake.stamp = 2
            return snap

        fake.accounts_snapshot = written_meanwhile
        source.take()
        assert source.due()

    def test_claude_config_is_parsed_once_per_change(self, temp_home, monkeypatch):
        from ccswap import switcher as module

        switcher = ClaudeAccountSwitcher()
        config = switcher._get_claude_config_path()
        read = switcher._read_json
        parsed = []
        monkeypatch.setattr(
            switcher, "_read_json", lambda path, **k: parsed.append(path) or read(path, **k))

        def write(email):
            config.write_text(json.dumps({"oauthAccount": {"emailAddress": email}}))

        write("a@example.com")
        # A file written just now is read every time: the next write may leave
        # its times, size and inode as they are.
        assert switcher._get_current_account() == switcher._get_current_account() == ("a@example.com", "")
        assert parsed == [config] * 2
        monkeypatch.setattr(module, "CONFIG_AT_REST_NS", -10**12)
        parsed.clear()
        for _ in range(3):
            assert switcher._get_current_account() == ("a@example.com", "")
        assert parsed == [config]
        write("someone-else@example.com")
        assert switcher._get_current_account() == ("someone-else@example.com", "")
        config.write_text("{")
        assert switcher._get_current_account() is None
        config.unlink()
        assert switcher._get_current_account() is None

    def test_the_login_is_found_without_parsing_the_file(self):
        from ccswap.fsutil import top_level_values

        keys = ("oauthAccount", "primaryApiKey")
        login = {"emailAddress": "a@example.com", "nested": {"x": [1, "}"]}}
        doc = {"numStartups": 3, "oauthAccount": login, "projects": {"/p": {"history": ["a\n  \"b\": 1"]}}}

        def values(doc, **kwargs):
            return top_level_values(json.dumps(doc, **{"indent": 2, **kwargs}).encode(), keys)

        assert values(doc) == (login, None)
        assert values({**doc, "primaryApiKey": "key"}) == (login, "key")
        assert values({"oauthAccount": None}) == (None, None)
        assert values({}) == (None, None)
        # Left to a full parse: other layouts, a second key of that name, a cut-off value.
        assert values(doc, indent=None) is None
        assert values({"oauthAccount": {}, "projects": {}}) is None
        assert values({"projects": {"oauthAccount": login}}) is None
        assert values({**doc, "projects": {"oauthAccount": login}}) is None
        assert top_level_values(json.dumps(doc, indent=2).encode()[:60], keys) is None

    def test_claude_is_read_again_for_its_own_files_only(self, temp_home):
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher.platform = Platform.LINUX
        switcher._write_json(switcher.sequence_file, {
            "activeAccountNumber": None, "sequence": [], "accounts": {}})
        config = switcher._get_claude_config_path()
        config.write_text(json.dumps({"oauthAccount": {"emailAddress": "a@example.com"}}))
        source = tui_data.SnapshotSource(switcher)
        source.take()
        source.take()  # the first one may write its own files
        assert not source.due()
        # Claude Code counts its starts, projects and tips in the same file.
        config.write_text(json.dumps(
            {"oauthAccount": {"emailAddress": "a@example.com"}, "numStartups": 12}))
        assert not source.due()
        # Another length: two writes in one tick of a coarse clock share their mtime.
        config.write_text(json.dumps(
            {"oauthAccount": {"emailAddress": "other@example.com"}, "numStartups": 12}))
        assert source.due()
        source.take()
        assert not source.due()
        switcher._write_json(switcher.sequence_file, {
            "activeAccountNumber": None, "sequence": [], "accounts": {}, "lastUpdated": "now"})
        assert source.due()
        source.take()
        switcher.platform = Platform.MACOS  # Keychain logins leave no file to watch
        assert source.due()

    def test_store_only_never_fetches(self, tmp_path):
        fake, source = self._source(tmp_path)
        source.take(store_only=True)
        assert fake.fetch_sets == [set()]

    def test_expired_sentinel_retained_until_fetched_at_advances(self, tmp_path):
        expired = make_account(
            1,
            active=True,
            entry=make_usage_at(100.0, sentinel=USAGE_TOKEN_EXPIRED),
        )
        fresh_same_stamp = make_account(1, active=True, entry=make_usage_at(100.0))
        fresh_new_stamp = make_account(1, active=True, entry=make_usage_at(101.0))
        fake, source = self._source(tmp_path, [expired])

        assert source.take().accounts[0].usage.sentinel == USAGE_TOKEN_EXPIRED
        fake._accounts = [fresh_same_stamp]
        assert source.take(store_only=True).accounts[0].usage.sentinel == USAGE_TOKEN_EXPIRED
        fake._accounts = [fresh_new_stamp]
        assert source.take(store_only=True).accounts[0].usage.sentinel is None

    def test_expired_sentinel_clears_once_credential_is_healthy_again(self, tmp_path):
        # Claude Code refreshed the rejected credential (a new fingerprint)
        # while a 429 backoff held `fetched_at` still: the badge must go.
        expired = make_account(
            1,
            active=True,
            entry=make_usage_at(100.0, sentinel=USAGE_TOKEN_EXPIRED),
            access_token_fp="fp-rejected",
        )
        healthy_same_stamp = make_account(
            1, active=True, entry=make_usage_at(100.0),
            access_token_fp="fp-refreshed",
        )
        fake, source = self._source(tmp_path, [expired])

        assert source.take().accounts[0].usage.sentinel == USAGE_TOKEN_EXPIRED
        fake._accounts = [healthy_same_stamp]
        assert source.take(store_only=True).accounts[0].usage.sentinel is None

    def test_expired_sentinel_clears_on_superseding_sentinel(self, tmp_path):
        expired = make_account(
            1,
            active=True,
            entry=make_usage_at(100.0, sentinel=USAGE_TOKEN_EXPIRED),
        )
        api_key = make_account(
            1,
            active=True,
            kind="api_key",
            entry=make_usage_at(None, sentinel=USAGE_API_KEY),
        )
        fake, source = self._source(tmp_path, [expired])

        source.take()
        fake._accounts = [api_key]
        assert source.take(store_only=True).accounts[0].usage.sentinel == USAGE_API_KEY

    def test_expired_sentinel_clears_on_identity_replacement(self, tmp_path):
        expired = make_account(
            1,
            active=True,
            email="old@example.com",
            entry=make_usage_at(100.0, sentinel=USAGE_TOKEN_EXPIRED),
        )
        replacement = make_account(
            1,
            active=True,
            email="new@example.com",
            entry=make_usage_at(100.0),
        )
        fake, source = self._source(tmp_path, [expired])

        source.take()
        fake._accounts = [replacement]
        assert source.take(store_only=True).accounts[0].usage.sentinel is None

    def test_late_worker_fetched_at_regression_is_rejected(self, tmp_path):
        newer = make_account(1, active=True, entry=make_usage_at(200.0, pct=80.0))
        older = make_account(1, active=True, entry=make_usage_at(100.0, pct=10.0))
        fake, source = self._source(tmp_path, [newer])

        source.take()
        fake._accounts = [older]
        snap = source.take(store_only=True)
        usage = snap.accounts[0].usage
        assert usage.fetched_at == 200.0
        assert usage.last_good["five_hour"]["pct"] == 80.0

    def test_late_expired_sentinel_cannot_replace_newer_usage(self, tmp_path):
        newer = make_account(1, active=True, entry=make_usage_at(200.0, pct=80.0))
        older = make_account(
            1,
            active=True,
            entry=make_usage_at(100.0, pct=10.0, sentinel=USAGE_TOKEN_EXPIRED),
        )
        fake, source = self._source(tmp_path, [newer])

        source.take()
        fake._accounts = [older]
        usage = source.take(store_only=True).accounts[0].usage
        assert usage.sentinel is None
        assert usage.fetched_at == 200.0
        assert usage.last_good["five_hour"]["pct"] == 80.0


def _labels(last_good) -> list[str]:
    from ccswap.tui.overview import account_windows

    return [w.label for w in account_windows(last_good)]


def _line(text, label: str) -> str:
    """The gauge row for one window label in an account block."""
    return next(l for l in text.plain.splitlines() if l.strip().startswith(label + " "))


class TestUsageRows:
    """The card's rows must mirror the CLI's _format_usage_lines semantics."""

    def test_absent_window_produces_no_row(self):
        entry = make_entry(pct5=47.0, pct7=None)  # annual plan: no 7d window
        assert _labels(entry.last_good) == ["5h"]

    def test_scoped_models_and_over_limit_marker(self):
        entry = make_entry(scoped=[("Fable", 100.0), ("Opus", 12.0)])
        assert _labels(entry.last_good) == ["5h", "7d", "Fable", "Opus"]
        fable = _line(card(make_account(1, entry=entry), 100), "Fable")
        # the marker stays terminal after the reset and its clock
        assert fable.endswith("(!)") and " · " in fable

    def test_spend_row_first_with_amounts(self):
        entry = make_entry(spend={"used": 12.5, "limit": 50.0, "pct": 25.0, "currency": "USD"})
        assert _labels(entry.last_good)[0] == "$$"
        assert "$12.50 / $50.00" in _line(card(make_account(1, entry=entry), 100), "$$")

    def test_reset_countdown_carries_its_clock(self):
        entry = make_entry(pct5=47.0)
        row = _line(card(make_account(1, entry=entry), 100), "5h")
        assert "resets " in row and row.split("resets ", 1)[1].count(" · ") == 1

    def test_spend_clock_sits_with_reset_not_after_amounts(self):
        entry = make_entry(
            spend={
                "used": 12.5,
                "limit": 50.0,
                "pct": 25.0,
                "currency": "USD",
                "resets_at": _iso_in(7200),
            }
        )
        spend = _line(card(make_account(1, entry=entry), 120), "$$")
        assert spend.index("resets") < spend.index(":") < spend.index("$12.50")

    def test_codex_weekly_row_and_banked_reset_text(self):
        from ccswap.reset_credit_display import reset_credit_display
        from ccswap.tui.widgets import credit_allowance_text, credits_text

        # Fixed time keeps the countdown and local date deterministic.
        now = 1_700_000_000.0
        usage = {
            "weekly": {"pct": 42.0},
            "reset_credits": {
                "available": 3,
                "expires_at": datetime.fromtimestamp(
                    now + 2 * 86400, timezone.utc
                ).isoformat(),
            },
            "credits": {
                "has_credits": True,
                "balance": 2500.0,
            },
            "credit_allowance": {
                "remaining": 4678.44787979126,
                "limit": 5000.0,
            },
        }

        assert _labels(usage) == ["wk"]
        assert reset_credit_display(usage, now).text == (
            f"3 banked · earliest expires in 2d 0h ({datetime.fromtimestamp(now + 2 * 86400).astimezone().strftime('%Y-%m-%d %H:%M %Z (%z)')})"
        )
        assert credits_text(usage, now) == "2,500.00 available"
        assert credit_allowance_text(usage, now) == (
            "4,678.45 remaining · 5,000.00 limit"
        )
        assert credit_allowance_text(usage, now, compact=True) == (
            "4,678.45 remaining"
        )

    def test_banked_resets_render_in_the_card_and_the_mini_line(self):
        """The banked-reset lines must actually render, in both themes."""
        from ccswap.tui.theme import CSWAP_LIGHT, Palette

        now = 1_700_000_000.0
        entry = UsageEntry(
            last_good={
                "weekly": {"pct": 42.0},
                "reset_credits": {"available": 3},
                "credits": {"has_credits": True, "balance": 2500.0},
                "credit_allowance": {"remaining": 4678.45, "limit": 5000.0},
            },
            fetched_at=now,
        )
        acc = make_account(1, active=True, entry=entry)
        for palette in (Palette.DARK, Palette.from_theme(CSWAP_LIGHT)):
            full = card(acc, 80, now=now, palette=palette).plain
            assert "Resets 3 banked" in full
            assert "Credits 2,500.00 available" in full
            assert "Allowance 4,678.45 remaining · 5,000.00 limit" in full
            one = mini(acc, now, palette=palette).plain
            assert "Resets 3 banked" in one
            assert "Credits 2,500.00 available" in one
            assert "Allowance 4,678.45 remaining" in one

    def test_no_credits_with_zero_balance_renders_as_none(self):
        from ccswap.tui.widgets import credits_text

        now = 1_700_000_000.0
        usage = {"credits": {"has_credits": False, "balance": 0.0}}
        assert credits_text(usage, now) == "none"
        assert credits_text(
            {"credits": {"has_credits": False, "limit_reached": True}}, now
        ) == "limit reached"
        assert credits_text(
            {"credits": {"has_credits": False, "unlimited": True}}, now
        ) == "unlimited"

        acc = make_account(
            1,
            active=True,
            entry=UsageEntry(last_good=usage, fetched_at=now),
        )
        rendered = card(acc, 80, now=now).plain
        assert "Credits none" in rendered
        assert "usage unavailable" not in rendered

    def test_no_data_no_rows(self):
        assert _labels(None) == []
        assert _labels({}) == []

    def test_window_without_a_figure_is_a_row_drawn_as_unknown(self):
        # ``utilization: null`` keeps its row with no pct; the card draws it as
        # "usage unknown", the one-line row as "?".
        entry = make_entry(pct5=47.0, pct7=12.0)
        entry.last_good["five_hour"]["pct"] = None
        now = time.time()
        assert _labels(entry.last_good) == ["5h", "7d"]
        row = _line(card(make_account(1, entry=entry), 80, now=now), "5h")
        assert "usage unknown" in row and "resets " in row and " 0%" not in row
        one = mini(make_account(2, entry=entry), now).plain
        assert one.index("5h") < one.index("?") < one.index("7d") < one.index("12%")

    @pytest.mark.parametrize("key", ["five_hour", "seven_day"])
    @pytest.mark.parametrize("width", [60, 70, 80])
    def test_unknown_row_stays_within_the_card_width(self, key, width):
        entry = make_entry(pct5=47.0, pct7=12.0)
        entry.last_good[key]["pct"] = None
        text = card(make_account(1, entry=entry), width, now=time.time()).plain
        assert all(len(line) <= width for line in text.splitlines()), text

    def test_seven_day_ahead_of_pace_marker(self):
        # 1 day elapsed of the week, 50% used -> far ahead of the ~14% expected.
        now = time.time()
        entry = UsageEntry(
            last_good={"seven_day": {"pct": 50.0, "resets_at": _iso_in(86400 * 6)}},
            fetched_at=now,
        )
        assert "ahead of pace" in _line(card(make_account(1, entry=entry), 100, now=now), "7d")

    def test_five_hour_never_shows_pace_marker(self):
        now = time.time()
        entry = UsageEntry(
            last_good={"five_hour": {"pct": 90.0, "resets_at": _iso_in(3600 * 4)}},
            fetched_at=now,
        )
        assert "pace" not in card(make_account(1, entry=entry), 100, now=now).plain

    def test_scoped_ahead_of_pace_marker(self):
        now = time.time()
        entry = UsageEntry(
            last_good={"scoped": [{"name": "Fable", "pct": 50.0, "resets_at": _iso_in(86400 * 6)}]},
            fetched_at=now,
        )
        assert "ahead of pace" in _line(card(make_account(1, entry=entry), 100, now=now), "Fable")

    def test_maxed_scoped_marker_wins_over_pace(self):
        now = time.time()
        entry = UsageEntry(
            last_good={"scoped": [{"name": "Fable", "pct": 100.0, "resets_at": _iso_in(86400 * 6)}]},
            fetched_at=now,
        )
        row = _line(card(make_account(1, entry=entry), 100, now=now), "Fable")
        assert "(!)" in row and "ahead of pace" not in row

    def test_no_pace_marker_without_fetched_at(self):
        now = time.time()
        entry = UsageEntry(
            last_good={"seven_day": {"pct": 50.0, "resets_at": _iso_in(86400 * 6)}},
        )
        assert "pace" not in card(make_account(1, entry=entry), 100, now=now).plain

    def test_narrow_drops_reset_clocks_and_rows_fit(self):
        # Wide rows carry every reset clock; the -narrow breakpoint keeps the
        # countdown only; any width cuts rather than wraps.
        entry = make_entry(
            spend={
                "used": 12.5,
                "limit": 50.0,
                "pct": 25.0,
                "currency": "USD",
                "resets_at": _iso_in(7200),
            }
        )
        acc = make_account(1, active=True, entry=entry)
        wide = card(acc, 120).plain.splitlines()[1:]
        assert all(":" in line.split("resets", 1)[1] for line in wide if "resets" in line)
        narrow = card(acc, 120, narrow=True).plain.splitlines()[1:]
        assert all(":" not in line.split("resets", 1)[1].split("$")[0] for line in narrow if "resets" in line)
        assert all(len(line) <= 40 for line in card(acc, 40).plain.splitlines())


class TestMiniAccountText:

    def _acc(self, window, pct, seconds, fetched_at):
        return make_account(1, entry=UsageEntry(
            last_good={window: {"pct": pct, "resets_at": _iso_in(seconds)}},
            fetched_at=fetched_at,
            age_s=0.0 if fetched_at else None,
        ))

    def test_seven_day_ahead_of_pace_marker(self):
        now = time.time()
        assert "(ahead)" in mini(self._acc("seven_day", 50.0, 86400 * 6, now), now).plain

    def test_five_hour_never_shows_pace_marker(self):
        now = time.time()
        assert "ahead" not in mini(self._acc("five_hour", 90.0, 3600 * 4, now), now).plain

    def test_no_pace_marker_without_fetched_at(self):
        now = time.time()
        assert "ahead" not in mini(self._acc("seven_day", 50.0, 86400 * 6, None), now).plain

    @pytest.mark.parametrize("show", [True, False])
    def test_org_tag_follows_show_tag(self, show):
        acc = dataclasses.replace(make_account(1, active=True), org_name="acme")
        assert ("[acme]" in card(acc, 80, show_tag=show).plain) is show
        assert ("[acme]" in mini(acc, time.time(), show_tag=show).plain) is show


class TestOrgTagSetting:
    @pytest.mark.parametrize(
        "mode, shown", [("on", (True, True, True)), ("off", (False, False, False))]
    )
    def test_org_tag_on_and_off_ignore_email_sharing(self, tmp_path, mode, shown):
        (tmp_path / "settings.json").write_text(json.dumps({"ui": {"orgTag": mode}}))
        accounts = [
            make_account(n, email=email)
            for n, email in ((1, "dup@example.com"), (2, "dup@example.com"), (3, "solo@example.com"))
        ]
        app = make_app(FakeSwitcher(accounts, tmp_path))
        app.snapshot = AccountsSnapshot(
            active_number=None, accounts=tuple(accounts), taken_at=time.time()
        )
        assert tuple(app.tag_shown(a) for a in accounts) == shown


class TestRunAction:
    def test_captures_output_and_payload(self):
        def fn():
            print("hello")
            return {"switched": True}

        result = tui_data.run_action(fn)
        assert result.ok and result.payload == {"switched": True}
        assert "hello" in result.output

    def test_switch_error_is_captured_not_raised(self):
        from ccswap.exceptions import ClaudeSwitchError

        def fn():
            raise ClaudeSwitchError("boom")

        result = tui_data.run_action(fn)
        assert not result.ok
        assert "boom" in result.output

    def test_unexpected_input_becomes_eoferror(self):
        def fn():
            input("should not block")

        result = tui_data.run_action(fn)
        assert not result.ok
        assert "interactive input" in result.output

    def test_first_line_strips_ansi(self):
        def fn():
            print("\x1b[1mBold headline\x1b[0m")

        assert tui_data.run_action(fn).first_line == "Bold headline"


# ---------------------------------------------------------------------------
# Pilot tests (async)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestSwitchBestModel:
    @pytest.mark.parametrize("model", ["", "sonnet"])
    async def test_b_passes_autoswitch_model_only_when_set(self, tmp_path, model):
        if model:
            (tmp_path / "settings.json").write_text(
                json.dumps({"autoswitch": {"model": model}})
            )
        fake = FakeSwitcher([make_account(1, active=True)], tmp_path)
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            app.do_switch_best("claude")
            await settle(pilot)
            assert ("switch", "best") in fake.calls
            assert fake.switch_kwargs == (
                {"models": ("sonnet",), "model_source": "autoswitch.model"}
                if model
                else {"models": (), "model_source": None}
            )


@pytest.mark.asyncio
class TestDashboard:
    async def test_panel_shows_active_full_and_others_mini(self, tmp_path):
        fake = FakeSwitcher(
            [
                make_account(1, active=True, entry=make_entry(47.0, 63.0)),
                make_account(2, entry=make_entry(92.0, 71.0)),
            ],
            tmp_path,
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            from ccswap.tui.widgets import AccountsPanel

            panel = app.screen.query_one(AccountsPanel).render_text().plain
            assert "user1@example.com" in panel and "ACTIVE" in panel
            assert "resets" in panel  # the active card is the full one
            assert "user2@example.com" in panel and "92%" in panel
            # the mini row is one line: short gauges, no reset countdowns
            mini_part = panel.split("user2@example.com", 1)[1]
            assert "\n" not in mini_part.strip() and "resets" not in mini_part

    async def test_disabled_marker_on_active_card_and_mini(self, tmp_path):
        # A disabled account is still shown; it's just annotated so the user
        # can see it's held out of auto-rotation — on the full card when it's
        # the active login, and on the one-line form otherwise.
        fake = FakeSwitcher(
            [
                make_account(1, active=True, disabled=True),
                make_account(2, disabled=True),
            ],
            tmp_path,
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            from ccswap.tui.widgets import AccountsPanel

            panel = app.screen.query_one(AccountsPanel).render_text().plain
            assert "ACTIVE" in panel  # still the active card
            # both the active card and the mini row carry the marker
            assert panel.count("(disabled)") == 2

    async def test_active_card_skips_absent_window_and_shows_scoped(self, tmp_path):
        fake = FakeSwitcher(
            [
                make_account(
                    1,
                    active=True,
                    entry=make_entry(pct5=47.0, pct7=None, scoped=[("Fable", 62.0)]),
                )
            ],
            tmp_path,
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            from ccswap.tui.widgets import AccountsPanel

            panel = app.screen.query_one(AccountsPanel).render_text().plain
            assert "5h" in panel
            assert "7d" not in panel  # annual plan: no invented row
            assert "usage unknown" not in panel
            assert "Fable" in panel and "62%" in panel

    async def test_mini_line_skips_absent_window(self, tmp_path):
        fake = FakeSwitcher(
            [
                make_account(1, active=True),
                make_account(2, entry=make_entry(pct5=92.0, pct7=None)),
            ],
            tmp_path,
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            from ccswap.tui.widgets import AccountsPanel

            panel = app.screen.query_one(AccountsPanel).render_text().plain
            mini_part = panel.split("user2@example.com", 1)[1]
            assert "5h ━━━━━╸  92%" in mini_part  # short gauge, then the figure
            assert "7d" not in mini_part

    async def test_menu_is_default_navigation_and_nests(self, tmp_path):
        fake = FakeSwitcher([make_account(1, active=True)], tmp_path)
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            from textual.widgets import ListView

            from ccswap.tui.widgets import MenuItem

            menu = app.screen.query_one("#menu", ListView)
            root_items = list(menu.query(MenuItem))
            ids = [item.action_id for item in root_items]
            assert ids == [
                "switch",
                "watch",
                "auto",
                "add-menu",
                "disable-menu",
                "remove-menu",
                "settings-menu",
                "quit",
            ]
            from textual.widgets import Static

            auto_item = next(item for item in root_items if item.action_id == "auto")
            assert auto_item.query_one(Static).render().plain == "Auto-switch view…"
            # nest into Add (index 3), then back out with escape
            await pilot.press("down", "down", "down", "enter")
            await pilot.pause()
            ids = [item.action_id for item in menu.query(MenuItem)]
            assert ids == [
                "add-login:claude",
                "add-token",
                "add-login:codex",
                "add-login:agy",
                "add-login:opencode-ultra",
                "add-login:grok",
                "back",
            ]
            await pilot.press("escape")
            await pilot.pause()
            ids = [item.action_id for item in menu.query(MenuItem)]
            assert ids[0] == "switch"

    async def test_usage_only_provider_renders_accounts_without_actions(
        self, tmp_path, monkeypatch
    ):
        from textual.widgets import ListView

        from ccswap import providers as registry
        from ccswap.tui.widgets import AccountItem, MenuItem

        usage_only = FakeSwitcher([make_account(7, active=True)], tmp_path)
        spec = registry.ProviderSpec(
            "fourth",
            "Fourth AI",
            registry.Capabilities(switch=False),
            lambda debug=False: usage_only,
        )
        monkeypatch.setitem(registry.PROVIDERS, "fourth", spec)
        app = make_app(FakeSwitcher([make_account(1, active=True)], tmp_path))
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            from ccswap.tui.widgets import AccountsPanel

            assert "Fourth AI" in app.screen.query_one(AccountsPanel).render_text().plain

            def ids() -> list[str]:
                menu = app.screen.query_one("#menu", ListView)
                return [i.action_id for i in menu.query(MenuItem)]

            await menu_select(pilot, "add-menu")
            assert "add-login:fourth" in ids()
            assert "add-token" in ids()  # still Claude's alone
            await pilot.press("escape")
            await menu_select(pilot, "disable-menu")
            assert not [i for i in ids() if ":fourth:" in i]
            await pilot.press("escape")
            await menu_select(pilot, "auto")
            assert app.screen.provider != "fourth"
            await pilot.press("escape")
            await pilot.pause()
            await menu_select(pilot, "switch")
            item = next(
                i for i in app.screen.query(AccountItem) if i.provider == "fourth"
            )
            listview = app.screen.query_one("#accounts", ListView)
            listview.index = list(listview.children).index(item)
            await pilot.pause()
            assert app.screen.check_action("switch_best", ()) is False
            app.do_switch("fourth", "7")
            app.do_switch_best("fourth")
            app.do_toggle_disabled("fourth", "7")
            app.open_auto("fourth")
            await settle(pilot)
            assert usage_only.calls == []
            assert type(app.screen).__name__ == "SwitchScreen"

    async def test_filtered_dashboard_shows_one_section_with_its_header(self, tmp_path):
        (tmp_path / "settings.json").write_text(json.dumps({"ui": {"view": "codex"}}))
        claude = FakeSwitcher([make_account(1, active=True)], tmp_path)
        codex = FakeSwitcher([make_account(2, active=True)], tmp_path)
        app = make_app(claude, codex)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            from ccswap.tui.widgets import AccountsPanel

            panel = app.screen.query_one(AccountsPanel).render_text().plain
            assert "Codex" in panel
            assert "Claude Code" not in panel

    async def test_flipping_view_repaints_an_already_pushed_switch_screen(self, tmp_path):
        claude = FakeSwitcher([make_account(1, active=True)], tmp_path)
        codex = FakeSwitcher([make_account(2, active=True)], tmp_path)
        app = make_app(claude, codex)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            await menu_select(pilot, "switch")
            from ccswap.tui.dashboard import SwitchScreen
            from ccswap.tui.widgets import AccountItem

            assert isinstance(app.screen, SwitchScreen)
            assert {item.provider for item in app.screen.query(AccountItem)} == {"claude", "codex"}
            app.apply_view("claude")
            await pilot.pause()
            await pilot.pause()
            assert {item.provider for item in app.screen.query(AccountItem)} == {"claude"}

    async def test_cursor_never_lands_on_a_divider_when_filtered(self, tmp_path):
        (tmp_path / "settings.json").write_text(json.dumps({"ui": {"view": "codex"}}))
        claude = FakeSwitcher([make_account(1, active=True)], tmp_path)
        codex = FakeSwitcher([make_account(2, active=True)], tmp_path)
        app = make_app(claude, codex)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            await menu_select(pilot, "switch")
            from textual.widgets import ListView
            from ccswap.tui.widgets import AccountItem

            highlighted = app.screen.query_one("#accounts", ListView).highlighted_child
            assert isinstance(highlighted, AccountItem)
            assert highlighted.provider == "codex"

    async def test_setting_the_view_persists_it(self, tmp_path):
        claude = FakeSwitcher([make_account(1, active=True)], tmp_path)
        codex = FakeSwitcher([make_account(2, active=True)], tmp_path)
        app = make_app(claude, codex)
        async with app.run_test() as pilot:
            await settle(pilot)
            app.apply_view("codex")
            assert json.loads((tmp_path / "settings.json").read_text())["ui"]["view"] == "codex"

    async def test_remove_menu_shows_alias_before_email(self, tmp_path):
        fake = FakeSwitcher(
            [
                make_account(1, active=True, alias="dev"),
                make_account(2, email="plain@example.com"),
            ],
            tmp_path,
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            from textual.widgets import ListView

            from ccswap.tui.widgets import MenuItem

            await menu_select(pilot, "remove-menu")
            from textual.widgets import Static

            menu = app.screen.query_one("#menu", ListView)
            labels = [
                item.query_one(Static).render().plain for item in menu.query(MenuItem)
            ]
            assert any("dev (user1@example.com)" in label for label in labels)
            assert any("plain@example.com" in label for label in labels)
            assert not any("(plain@example.com)" in label for label in labels)

    async def test_remove_menu_label_renders_bracket_tag_literally(self, tmp_path):
        # The remove menu labels each account with `[{display_tag}]`, and an
        # org name of "red" makes that literally "[red]" — a valid Rich
        # color markup tag. MenuItem must render it as text, not consume it
        # as styling (which would silently drop the tag from the label).
        (tmp_path / "settings.json").write_text(json.dumps({"ui": {"orgTag": "on"}}))
        fake = FakeSwitcher(
            [dataclasses.replace(make_account(1, active=True), org_name="red")],
            tmp_path,
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            from textual.widgets import ListView, Static

            from ccswap.tui.widgets import MenuItem

            await menu_select(pilot, "remove-menu")
            menu = app.screen.query_one("#menu", ListView)
            labels = [
                item.query_one(Static).render().plain for item in menu.query(MenuItem)
            ]
            assert any("[red]" in label for label in labels)

    async def test_org_tag_auto_tags_only_shared_email_on_every_view(self, tmp_path):
        from textual.widgets import ListView, Static

        from ccswap.tui.widgets import AccountCard, AccountsPanel, MenuItem

        accounts = [
            dataclasses.replace(
                make_account(n, active=n == 1, email=email), org_name=org
            )
            for n, email, org in (
                (1, "dup@example.com", "orgA"),
                (2, "dup@example.com", "orgB"),
                (3, "solo@example.com", "solo"),
            )
        ]
        app = make_app(FakeSwitcher(accounts, tmp_path))

        def tags(text: str) -> set[str]:
            return {o for o in ("orgA", "orgB", "solo") if f"[{o}]" in text}

        async with app.run_test(size=(100, 32)) as pilot:
            # Menus entered by action, not keys: one pause instead of five.
            await app.workers.wait_for_complete(
                [w for w in app.workers if w.group != "engine"]
            )
            assert tags(app.screen.query_one(AccountsPanel).render_text().plain) == {
                "orgA", "orgB"
            }
            await app.screen._dispatch("remove-menu")
            menu = app.screen.query_one("#menu", ListView)
            labels = " ".join(
                item.query_one(Static).render().plain for item in menu.query(MenuItem)
            )
            assert tags(labels) == {"orgA", "orgB"}
            app.screen.action_open_switch()
            await pilot.pause()
            cards = " ".join(c.render().plain for c in app.screen.query(AccountCard))
            assert tags(cards) == {"orgA", "orgB"}

    async def test_back_menu_entry_pops_submenu(self, tmp_path):
        fake = FakeSwitcher([make_account(1, active=True)], tmp_path)
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            from textual.widgets import ListView

            from ccswap.tui.widgets import MenuItem

            await menu_select(pilot, "add-menu")
            await menu_select(pilot, "back")
            menu = app.screen.query_one("#menu", ListView)
            ids = [item.action_id for item in menu.query(MenuItem)]
            assert ids[0] == "switch"

    async def test_both_sections_render_at_once_with_overlapping_slots(self, tmp_path):
        claude = FakeSwitcher(
            [
                make_account(1, active=True, email="claude-active@example.com"),
                make_account(2, email="claude-mini@example.com"),
            ],
            tmp_path,
        )
        codex = FakeSwitcher(
            [
                make_account(1, active=True, email="codex-active@example.com"),
                make_account(2, email="codex-mini@example.com"),
            ],
            tmp_path,
        )
        app = make_app(claude, codex)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            from ccswap.tui.widgets import AccountsPanel

            panel = app.screen.query_one(AccountsPanel).render_text().plain
            assert panel.index("Claude Code") < panel.index("Codex")
            claude_section, codex_section = panel.split("Codex", 1)
            assert "claude-active@example.com" in claude_section
            assert "claude-mini@example.com" in claude_section
            assert "codex-active@example.com" not in claude_section
            assert "codex-active@example.com" in codex_section
            assert "codex-mini@example.com" in codex_section
            assert "claude-active@example.com" not in codex_section

            # In each provider section the active overlapping slot 1 is the
            # expanded card (marker + bar); slot 2 is the bar-free mini row.
            for section, active_email, mini_email in (
                (claude_section, "claude-active@example.com", "claude-mini@example.com"),
                (codex_section, "codex-active@example.com", "codex-mini@example.com"),
            ):
                active_part, mini_part = section.split(mini_email, 1)
                active_part = active_part.split(active_email, 1)[1]
                assert "ACTIVE" in active_part and "━" in active_part
                # The mini row is one line of short gauges, no reset text.
                assert "ACTIVE" not in mini_part and "resets" not in mini_part

    async def test_dashboard_collects_both_provider_sources_without_mode_toggle(
        self, tmp_path
    ):
        """Rewrite of the removed provider-menu test: its source-selection
        intent is now stronger because both injected sources stay live."""
        claude = FakeSwitcher(
            [make_account(1, active=True, email="claude@example.com")], tmp_path
        )
        codex = FakeSwitcher(
            [make_account(7, active=True, email="codex@example.com")], tmp_path
        )
        app = make_app(claude, codex)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            assert snap_of(app, "claude").accounts[0].email == "claude@example.com"
            assert snap_of(app, "codex").accounts[0].email == "codex@example.com"
            assert claude.fetch_sets == [None]
            assert codex.fetch_sets == [None]

    async def test_switch_routes_to_the_right_provider(self, tmp_path):
        claude = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        codex = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(claude, codex)
        async with app.run_test(size=(100, 48)) as pilot:
            await settle(pilot)
            await pilot.press("s")
            await pilot.pause()
            from textual.widgets import ListView

            from ccswap.tui.widgets import AccountItem

            listview = app.screen.query_one("#accounts", ListView)
            items = list(listview.query(AccountItem))
            assert [(item.provider, item.number) for item in items] == [
                ("claude", "1"),
                ("claude", "2"),
                ("codex", "1"),
                ("codex", "2"),
            ]
            listview.index = next(
                index
                for index, item in enumerate(listview.children)
                if isinstance(item, AccountItem)
                and (item.provider, item.number) == ("codex", "2")
            )
            await pilot.press("enter")
            await settle(pilot)
            assert codex.calls == []  # Codex restarts: it asks first
            await pilot.press("y")
            await settle(pilot)
            assert codex.calls == [("switch_to", "2")]
            assert claude.calls == []

    async def test_switch_screen_groups_rows_under_provider_dividers(self, tmp_path):
        claude = FakeSwitcher([make_account(1, active=True), make_account(2)], tmp_path)
        codex = FakeSwitcher([make_account(1, active=True), make_account(2)], tmp_path)
        app = make_app(claude, codex)
        async with app.run_test(size=(100, 48)) as pilot:
            await settle(pilot)
            await pilot.press("s")
            await pilot.pause()
            from textual.widgets import ListView

            from ccswap.tui.widgets import AccountItem, ProviderDivider

            listview = app.screen.query_one("#accounts", ListView)
            children = list(listview.children)
            dividers = [
                (index, item.provider)
                for index, item in enumerate(children)
                if isinstance(item, ProviderDivider)
            ]
            assert [provider for _index, provider in dividers] == ["claude", "codex"]
            for position, (index, provider) in enumerate(dividers):
                next_divider = (
                    dividers[position + 1][0]
                    if position + 1 < len(dividers)
                    else len(children)
                )
                assert [
                    item.provider
                    for item in children[index + 1 : next_divider]
                    if isinstance(item, AccountItem)
                ] == [provider, provider]

    async def test_account_cursor_wrap_skips_provider_dividers(self, tmp_path):
        claude = FakeSwitcher([make_account(1, active=True)], tmp_path)
        codex = FakeSwitcher([make_account(1, active=True)], tmp_path)
        app = make_app(claude, codex)
        async with app.run_test(size=(100, 48)) as pilot:
            await settle(pilot)
            await pilot.press("s")
            await pilot.pause()
            from textual.widgets import ListView

            from ccswap.tui.widgets import AccountItem

            listview = app.screen.query_one("#accounts", ListView)
            listview.index = next(
                index
                for index, item in enumerate(listview.children)
                if isinstance(item, AccountItem)
            )
            await pilot.press("up")
            assert isinstance(listview.children[listview.index], AccountItem)
            await pilot.press("down")
            assert isinstance(listview.children[listview.index], AccountItem)

    async def test_switch_first_build_places_cursor_on_active_account_row(self, tmp_path):
        claude = FakeSwitcher([make_account(1)], tmp_path)
        codex = FakeSwitcher([make_account(7, active=True)], tmp_path)
        app = make_app(claude, codex)
        async with app.run_test(size=(100, 48)) as pilot:
            await settle(pilot)
            await pilot.press("s")
            await pilot.pause()
            from textual.widgets import ListView

            from ccswap.tui.widgets import AccountItem

            listview = app.screen.query_one("#accounts", ListView)
            item = listview.children[listview.index]
            assert isinstance(item, AccountItem)
            assert (item.provider, item.number) == ("codex", "7")

    async def test_empty_provider_contributes_no_list_divider(self, tmp_path):
        app = make_app(FakeSwitcher([make_account(1, active=True)], tmp_path))
        async with app.run_test(size=(100, 48)) as pilot:
            await settle(pilot)
            await pilot.press("s")
            await pilot.pause()
            from textual.widgets import ListView

            from ccswap.tui.widgets import ProviderDivider

            listview = app.screen.query_one("#accounts", ListView)
            assert [
                item.provider
                for item in listview.children
                if isinstance(item, ProviderDivider)
            ] == ["claude"]

    async def test_same_email_in_both_providers_stays_two_rows(self, tmp_path):
        shared = "same@example.com"
        claude_acc = dataclasses.replace(
            make_account(
                1,
                active=True,
                email=shared,
                entry=make_usage_at(100.0, pct=11.0),
            ),
            org_name="Claude Org",
            alias="claude-alias",
        )
        codex_acc = dataclasses.replace(
            make_account(
                1,
                active=True,
                email=shared,
                entry=make_usage_at(200.0, pct=77.0),
            ),
            org_name="Codex Org",
            alias="codex-alias",
        )
        # The panel assertions below read each row's [org] tag.
        (tmp_path / "settings.json").write_text('{"ui": {"orgTag": "on"}}')
        app = make_app(
            FakeSwitcher([claude_acc], tmp_path),
            FakeSwitcher([codex_acc], tmp_path),
        )
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            # Exercise the older-normal-after-newer-store merge branch with
            # an identity shared across providers. Only Claude's canonical
            # usage may advance; Codex must retain its independent row.
            claude_current = snap_of(app, "claude")
            claude_advanced = dataclasses.replace(
                claude_current,
                accounts=(
                    dataclasses.replace(
                        claude_current.accounts[0], usage=make_usage_at(300.0, pct=33.0),
                        use_plan={"state": "use-now", "until": None, "unused_pct": None, "why": None},
                    ),
                ),
            )
            app._apply_snapshot(
                "claude",
                app._applied_generation["claude"] - 1,
                "normal",
                claude_advanced,
            )
            await pilot.pause()

            claude_row = snap_of(app, "claude").accounts[0]
            codex_row = snap_of(app, "codex").accounts[0]
            assert (claude_row.usage.fetched_at, codex_row.usage.fetched_at) == (
                300.0,
                200.0,
            )
            # The use plan was computed on the merged usage, so it comes along.
            assert claude_row.use_plan["state"] == "use-now"
            assert (
                claude_row.org_uuid,
                claude_row.org_name,
                claude_row.alias,
                claude_row.usage.last_good["five_hour"]["pct"],
            ) == ("", "Claude Org", "claude-alias", 33.0)
            assert (
                codex_row.org_uuid,
                codex_row.org_name,
                codex_row.alias,
                codex_row.usage.last_good["five_hour"]["pct"],
            ) == ("", "Codex Org", "codex-alias", 77.0)
            from ccswap.tui.widgets import AccountsPanel

            panel = app.screen.query_one(AccountsPanel).render_text().plain
            claude_section, codex_section = panel.split("Codex", 1)
            assert (
                claude_section.count(shared) == 1
                and "claude-alias" in claude_section
                and "Claude Org" in claude_section
                and "33%" in claude_section
            )
            assert (
                codex_section.count(shared) == 1
                and "codex-alias" in codex_section
                and "Codex Org" in codex_section
                and "77%" in codex_section
            )

    async def test_codex_config_error_does_not_blank_claude(
        self, tmp_path, monkeypatch
    ):
        claude = FakeSwitcher(
            [make_account(1, active=True, email="safe@example.com")], tmp_path
        )
        codex = BlockingErrorSnapshotSwitcher([], tmp_path)
        app = make_app(claude, codex, manual_poll=True)
        async with app.run_test(size=(100, 32)) as pilot:
            await wait_event(codex.started)
            await settle(pilot, group="refresh-normal:claude")
            from ccswap.tui.dashboard import DashboardScreen
            from ccswap.tui.widgets import AccountsPanel

            widget = app.screen.query_one(AccountsPanel)
            refresh_errors: list[str] = []
            original_refresh = widget.refresh

            def tracked_refresh(*args, **kwargs):
                refresh_errors.append(app._last_refresh_error["codex"])
                return original_refresh(*args, **kwargs)

            monkeypatch.setattr(widget, "refresh", tracked_refresh)
            codex.release.set()
            async with asyncio.timeout(10):
                while not refresh_errors or not refresh_errors[-1]:
                    await pilot.pause()

            assert isinstance(app.screen, DashboardScreen) and widget.is_mounted
            # A slow runner may repaint once before the error lands; the
            # repaint that matters is the one carrying it.
            assert refresh_errors and refresh_errors[-1] == "malformed Codex sequence.json"
            mounted_panel = widget.render_text().plain
            assert "safe@example.com" in mounted_panel
            assert "Codex" in mounted_panel
            assert "malformed Codex sequence.json" in mounted_panel
            assert mounted_panel.rsplit("Codex", 1)[1].strip() != "loading…"

    async def test_zero_codex_accounts_keeps_claude_and_hides_empty_section(
        self, tmp_path
    ):
        app = make_app(
            FakeSwitcher(
                [make_account(1, active=True, email="only-claude@example.com")],
                tmp_path,
            )
        )
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            from ccswap.tui.widgets import AccountsPanel

            panel = app.screen.query_one(AccountsPanel).render_text().plain
            assert "only-claude@example.com" in panel
            assert "Claude Code" in panel
            assert "Codex" not in panel

    async def test_second_action_while_busy_is_refused(self, tmp_path):
        claude = BlockingActionSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        codex = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(claude, codex)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            app.do_switch("claude", "2")
            await wait_event(claude.switch_started)
            assert app.busy is True
            app.do_switch("codex", "2")
            assert codex.calls == []
            claude.switch_release.set()
            await settle(pilot)
            assert claude.calls == [("switch_to", "2")]
            assert codex.calls == []

    async def test_vim_keys_move_menu_cursor(self, tmp_path):
        fake = FakeSwitcher([make_account(1, active=True)], tmp_path)
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            from textual.widgets import ListView

            menu = app.screen.query_one("#menu", ListView)
            assert menu.index == 0
            await pilot.press("j")
            assert menu.index == 1
            await pilot.press("k")
            assert menu.index == 0

    async def test_menu_cursor_wraps_in_both_directions(self, tmp_path):
        fake = FakeSwitcher([make_account(1, active=True)], tmp_path)
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            from textual.widgets import ListView

            menu = app.screen.query_one("#menu", ListView)
            panel = app.screen.query_one("#accounts-panel")
            last = len(menu.children) - 1
            assert menu.index == 0
            await pilot.press("up")  # above the menu: the account row
            assert menu.index is None and panel.cursor == ("claude", "1")
            await pilot.press("up")  # above the first row: wraps to the end
            assert menu.index == last and panel.cursor is None
            await pilot.press("down")  # past the end: wraps to the account
            assert panel.cursor == ("claude", "1")
            await pilot.press("j")
            assert menu.index == 0
            await pilot.press("k", "k")
            assert menu.index == last

    async def test_s_opens_switch_screen_and_enter_switches(self, tmp_path):
        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            await pilot.press("s")
            await pilot.pause()
            from textual.widgets import ListView

            from ccswap.tui.dashboard import DashboardScreen, SwitchScreen
            from ccswap.tui.widgets import AccountItem

            assert isinstance(app.screen, SwitchScreen)
            listview = app.screen.query_one("#accounts", ListView)
            items = list(listview.query(AccountItem))
            assert [item.number for item in items] == ["1", "2"]
            assert isinstance(listview.children[listview.index], AccountItem)
            assert listview.children[listview.index].number == "1"  # active account
            await pilot.press("down", "enter")
            await settle(pilot)
            assert ("switch_to", "2") in fake.calls
            assert isinstance(app.screen, DashboardScreen)  # popped back
            assert snap_of(app).active_number == "2"

    async def test_switch_screen_escape_backs_out(self, tmp_path):
        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            await pilot.press("enter")  # menu: Switch account…
            await pilot.pause()
            from ccswap.tui.dashboard import DashboardScreen, SwitchScreen

            assert isinstance(app.screen, SwitchScreen)
            await pilot.press("escape")
            await pilot.pause()
            assert isinstance(app.screen, DashboardScreen)
            assert not any(call[0] == "switch_to" for call in fake.calls)

    async def test_remove_via_menu_confirms_then_removes(self, tmp_path):
        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            await menu_select(pilot, "remove-menu")
            await menu_select(pilot, "remove:claude:2")
            from ccswap.tui.modals import ConfirmModal

            assert isinstance(app.screen, ConfirmModal)
            await pilot.press("y")
            await settle(pilot)
            assert ("remove", "2", True) in fake.calls

    async def test_remove_acts_on_the_row_the_user_picked(self, temp_home):
        """The list is drawn once and the snapshot is polled under it: the slot
        holds another account by the pick, and a third by the answer."""
        switcher = _managing(_TWO_ORGS)
        fake = RealRosterSwitcher(switcher, temp_home)
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            await menu_select(pilot, "remove-menu")
            ClaudeAccountSwitcher().swap_accounts("1", "2")
            app.snapshots["claude"] = fake.accounts_snapshot()
            await menu_select(pilot, "remove:claude:2")
            dialog = app.screen.query_one(".modal-body").render().plain
            ClaudeAccountSwitcher().add_account_from_token(
                "tok-c", "c@x.com", slot=2, assume_yes=True
            )
            app.snapshots["claude"] = fake.accounts_snapshot()
            await pilot.press("y")
            await settle(pilot)
            from ccswap.tui.modals import OutputModal

            assert isinstance(app.screen, OutputModal)
            screen = app.screen.query_one(".modal-output Static").render().plain
        assert "Remove account 2 (me@x.com [org-two])?" in dialog
        assert "Slot 2 now holds c@x.com [personal]; it held me@x.com [org-two]" in (
            " ".join(screen.split())
        )
        assert sorted(row["email"] for row in fake.rows().values()) == [
            "c@x.com", "me@x.com",
        ]

    async def test_remove_line_keeps_its_row_when_the_menu_is_built_twice(
        self, tmp_path
    ):
        fake = FakeSwitcher([make_account(1, active=True), make_account(2)], tmp_path)
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            await menu_select(pilot, "remove-menu")
            fake._accounts[1] = make_account(2, email="later@example.com")
            app.snapshots["claude"] = fake.accounts_snapshot()
            await app.screen._dispatch("remove-menu")  # a second Enter, before a redraw
            await pilot.pause()
            await menu_select(pilot, "back")
            from textual.widgets import ListView, Static

            line = app.screen.query_one("#menu", ListView).children[1]
            label = line.query_one(Static).render().plain
            await menu_select(pilot, "remove:claude:2")
            dialog = app.screen.query_one(".modal-body").render().plain
        assert "user2@example.com" in label
        assert "user2@example.com" in dialog

    async def test_remove_via_menu_cancel_is_safe(self, tmp_path):
        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            await menu_select(pilot, "remove-menu")
            await menu_select(pilot, "remove:claude:1")
            await pilot.press("n")
            await settle(pilot)
            assert not any(call[0] == "remove" for call in fake.calls)

    async def test_disable_via_menu_toggles_without_confirm(self, tmp_path):
        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            await menu_select(pilot, "disable-menu")
            await menu_select(pilot, "disable:claude:2")  # no modal — direct action
            await settle(pilot)
            assert ("set_disabled", "2", True) in fake.calls
            # the submenu pops back to root after the toggle
            from textual.widgets import ListView

            from ccswap.tui.widgets import MenuItem

            menu = app.screen.query_one("#menu", ListView)
            ids = [item.action_id for item in menu.query(MenuItem)]
            assert ids[0] == "switch"

    async def test_disable_menu_row_reflects_state_and_re_enables(self, tmp_path):
        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2, disabled=True)],
            tmp_path,
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            await menu_select(pilot, "disable-menu")
            from textual.widgets import ListView, Static

            from ccswap.tui.widgets import MenuItem

            menu = app.screen.query_one("#menu", ListView)
            labels = [
                item.query_one(Static).render().plain for item in menu.query(MenuItem)
            ]
            # the already-disabled account offers to enable; the active one to disable
            assert any("(disabled)" in label and "enable" in label for label in labels)
            assert any("disable" in label and "(disabled)" not in label for label in labels)
            # selecting the disabled account flips it back on
            await menu_select(pilot, "disable:claude:2")
            await settle(pilot)
            assert ("set_disabled", "2", False) in fake.calls

    async def test_modal_arrow_keys_choose_button(self, tmp_path):
        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            await menu_select(pilot, "remove-menu")
            await menu_select(pilot, "remove:claude:2")  # → confirm modal
            # focus starts on the confirm button; → moves to Cancel, enter presses it
            await pilot.press("right", "enter")
            await settle(pilot)
            assert not any(call[0] == "remove" for call in fake.calls)
            # reopen (menu index still on account 2), ← back to confirm, press it
            await pilot.press("enter")
            await pilot.pause()
            await pilot.press("right", "left", "enter")
            await settle(pilot)
            assert ("remove", "2", True) in fake.calls

    async def test_full_refresh_binding(self, tmp_path):
        fake = FakeSwitcher([make_account(1, active=True)], tmp_path)
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            await pilot.press("f")
            await settle(pilot)
            assert fake.fetch_sets[-1] is None  # full on-demand pass

    async def test_add_token_via_menu_passes_assume_yes(self, tmp_path):
        fake = FakeSwitcher([make_account(1, active=True)], tmp_path)
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            await menu_select(pilot, "add-menu")
            await menu_select(pilot, "add-token")
            from textual.widgets import Input

            app.screen.query_one("#token", Input).value = "sk-ant-oat01-test"
            app.screen.query_one("#slot", Input).value = "5"
            await pilot.click("#add")
            await settle(pilot)
            assert ("add_token", "sk-ant-oat01-test", None, 5, True) in fake.calls
            assert fake.shown == [{}]  # slot 5 was shown as free

    async def test_add_token_overwrite_hands_over_the_row_it_named(self, tmp_path):
        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            await menu_select(pilot, "add-menu")
            await menu_select(pilot, "add-token")
            from textual.widgets import Input

            app.screen.query_one("#token", Input).value = "sk-ant-oat01-test"
            app.screen.query_one("#slot", Input).value = "2"
            await pilot.click("#add")
            await pilot.pause()
            fake._accounts[1] = make_account(2, email="later@example.com")
            app.snapshots["claude"] = fake.accounts_snapshot()
            await pilot.press("y")
            await settle(pilot)
            assert [row["email"] for row in fake.shown] == ["user2@example.com"]

    async def test_add_token_with_a_slot_waits_for_the_account_list(self, tmp_path):
        release = threading.Event()

        class NoListYet(FakeSwitcher):
            def accounts_snapshot(self, fetch: set[str] | None = None):
                release.wait(timeout=5)
                return super().accounts_snapshot(fetch)

        fake = NoListYet([make_account(2)], tmp_path)
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            try:
                await menu_select(pilot, "add-menu")
                await menu_select(pilot, "add-token")
                from textual.widgets import Input

                app.screen.query_one("#token", Input).value = "sk-ant-oat01-test"
                app.screen.query_one("#slot", Input).value = "2"
                await pilot.click("#add")
                await pilot.pause()
                said = [n.message for n in app._notifications]
            finally:
                release.set()
            await settle(pilot)
        assert any("account list is still loading" in message for message in said)
        assert not any(call[0] == "add_token" for call in fake.calls)

    async def test_add_token_occupied_slot_asks_first(self, tmp_path):
        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            await menu_select(pilot, "add-menu")
            await menu_select(pilot, "add-token")
            from textual.widgets import Input

            app.screen.query_one("#token", Input).value = "sk-ant-oat01-test"
            app.screen.query_one("#slot", Input).value = "2"
            await pilot.click("#add")
            await pilot.pause()
            from ccswap.tui.modals import ConfirmModal

            assert isinstance(app.screen, ConfirmModal)  # overwrite confirm
            await pilot.press("n")
            await settle(pilot)
            assert not any(call[0] == "add_token" for call in fake.calls)

    @pytest.mark.parametrize(
        "view, shown",
        [
            ("combined", ["Claude Code", "Codex", "Antigravity", "OpenCode", "Grok"]),
            ("claude", ["Claude Code"]),
            ("codex", ["Codex"]),
            ("agy", ["Antigravity"]),
            ("opencode-ultra", ["OpenCode"]),
            ("grok", ["Grok"]),
        ],
    )
    async def test_empty_state_lists_the_view_providers_commands(self, tmp_path, view, shown):
        from ccswap.tui.widgets import AccountsPanel

        (tmp_path / "settings.json").write_text(json.dumps({"ui": {"view": view}}))
        fake = FakeSwitcher([], tmp_path)
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            panel = app.screen.query_one(AccountsPanel).render_text().plain
            lines = panel.splitlines()
            assert lines[0] == "No accounts yet. Sign in to a tool, then save that login:"
            listed = [line.split()[0] for line in lines if line.startswith("  ")]
            assert listed == [name.split()[0] for name in shown]
            commands = {
                "Claude Code": "ccswap add",
                "Codex": "ccswap codex add",
                "Antigravity": "ccswap agy add",
                "OpenCode": "ccswap opencode-ultra add",
                "Grok": "ccswap grok add",
            }
            for name in shown:
                assert any(l.strip().startswith(name) and l.endswith(commands[name]) for l in lines)
            assert lines[-1] == "Or pick Add account… in the menu below."

    async def test_empty_state_needs_every_view_provider_empty(self, tmp_path):
        from ccswap.tui.widgets import AccountsPanel

        app = make_app(FakeSwitcher([], tmp_path), FakeSwitcher([make_account(1, active=True)], tmp_path))
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            assert "No accounts yet" not in app.screen.query_one(AccountsPanel).render_text().plain

    async def test_palette_offers_only_ccswap_commands(self, tmp_path):
        from ccswap.tui.app import CswapApp
        from ccswap.tui.commands import AccountCommands
        from textual.system_commands import SystemCommandsProvider

        assert CswapApp.ENABLE_COMMAND_PALETTE is True
        assert CswapApp.COMMANDS == {SystemCommandsProvider, AccountCommands}
        app = make_app(FakeSwitcher([make_account(1, active=True)], tmp_path))
        async with app.run_test() as pilot:
            await settle(pilot)
            titles = {c.title for c in app.get_system_commands(app.screen)}
            assert not titles & {"Screenshot", "Theme", "Maximize"}
            assert {"Keys", "Quit"} <= titles


@pytest.mark.asyncio
class TestWatchScreen:
    def _fake(self, tmp_path):
        return FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )

    async def test_w_opens_monitor_without_cursor(self, tmp_path):
        app = make_app(self._fake(tmp_path))
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            await pilot.press("w")
            await pilot.pause()
            from textual.widgets import ListView

            from ccswap.tui.dashboard import WatchScreen
            from ccswap.tui.widgets import AccountItem

            assert isinstance(app.screen, WatchScreen)
            listview = app.screen.query_one("#accounts", ListView)
            assert len(list(listview.query(AccountItem))) == 2  # full cards
            assert listview.index is None  # monitor mode: no cursor
            await pilot.press("enter")  # inert while just watching
            await settle(pilot)
            assert not any(call[0] == "switch_to" for call in fake_calls(app))

    async def test_watch_screen_groups_rows_under_provider_dividers(self, tmp_path):
        claude = FakeSwitcher([make_account(1, active=True), make_account(2)], tmp_path)
        codex = FakeSwitcher([make_account(1, active=True), make_account(2)], tmp_path)
        app = make_app(claude, codex)
        async with app.run_test(size=(100, 48)) as pilot:
            await settle(pilot)
            await pilot.press("w")
            await pilot.pause()
            from textual.widgets import ListView

            from ccswap.tui.widgets import AccountItem, ProviderDivider

            listview = app.screen.query_one("#accounts", ListView)
            children = list(listview.children)
            dividers = [
                (index, item.provider)
                for index, item in enumerate(children)
                if isinstance(item, ProviderDivider)
            ]
            assert [provider for _index, provider in dividers] == ["claude", "codex"]
            for position, (index, provider) in enumerate(dividers):
                next_divider = (
                    dividers[position + 1][0]
                    if position + 1 < len(dividers)
                    else len(children)
                )
                assert [
                    item.provider
                    for item in children[index + 1 : next_divider]
                    if isinstance(item, AccountItem)
                ] == [provider, provider]

    async def test_filtered_watch_does_not_select_by_combined_indices(self, tmp_path):
        (tmp_path / "settings.json").write_text(json.dumps({"ui": {"view": "codex"}}))
        claude = FakeSwitcher(
            [make_account(1), make_account(2), make_account(3)], tmp_path
        )
        codex = FakeSwitcher(
            [make_account(10, active=True), make_account(11)], tmp_path
        )
        app = make_app(claude, codex)
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            await pilot.press("w", "s")
            await pilot.pause()
            from textual.widgets import ListView

            from ccswap.tui.widgets import AccountItem

            highlighted = app.screen.query_one("#accounts", ListView).highlighted_child
            assert isinstance(highlighted, AccountItem)
            assert (highlighted.provider, highlighted.number) == ("codex", "10")

    async def test_s_arms_selection_switch_stays_watching(self, tmp_path):
        fake = self._fake(tmp_path)
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            await pilot.press("w")
            await pilot.pause()
            await pilot.press("s")
            await pilot.pause()
            from textual.widgets import ListView

            from ccswap.tui.dashboard import WatchScreen
            from ccswap.tui.widgets import AccountItem

            listview = app.screen.query_one("#accounts", ListView)
            assert isinstance(listview.children[listview.index], AccountItem)
            assert listview.children[listview.index].number == "1"  # active account
            await pilot.press("down", "enter")
            await settle(pilot)
            assert ("switch_to", "2") in fake.calls
            assert isinstance(app.screen, WatchScreen)  # stayed watching
            assert app.screen.query_one("#accounts", ListView).index is None
            assert snap_of(app).active_number == "2"

    async def test_escape_disarms_then_leaves(self, tmp_path):
        fake = self._fake(tmp_path)
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            await pilot.press("w")
            await pilot.pause()
            await pilot.press("s")
            await pilot.pause()
            await pilot.press("escape")  # disarm selection only
            await pilot.pause()
            from textual.widgets import ListView

            from ccswap.tui.dashboard import DashboardScreen, WatchScreen

            assert isinstance(app.screen, WatchScreen)
            assert app.screen.query_one("#accounts", ListView).index is None
            await pilot.press("escape")  # now leave
            await pilot.pause()
            assert isinstance(app.screen, DashboardScreen)
            assert not any(call[0] == "switch_to" for call in fake.calls)

    async def test_menu_watch_entry_opens_it(self, tmp_path):
        app = make_app(self._fake(tmp_path))
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            await menu_select(pilot, "watch")
            from ccswap.tui.dashboard import WatchScreen

            assert isinstance(app.screen, WatchScreen)

    async def test_app_start_watch_stacks_over_dashboard(self, tmp_path):
        app = make_app(self._fake(tmp_path), start="watch")
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            from ccswap.tui.dashboard import DashboardScreen, WatchScreen

            assert isinstance(app.screen, WatchScreen)
            await pilot.press("escape")
            await pilot.pause()
            assert isinstance(app.screen, DashboardScreen)

    async def test_blocked_normal_allows_store_only_repaint_without_stale_overpaint(
        self, tmp_path
    ):
        normal = make_account(1, active=True, entry=make_usage_at(100.0, pct=10.0))
        store = make_account(1, active=True, entry=make_usage_at(200.0, pct=80.0))
        fake = BlockingSnapshotSwitcher(normal, store, tmp_path)
        app = make_app(fake, manual_poll=True)

        async with app.run_test(size=(100, 40)) as pilot:
            await wait_event(fake.normal_started)
            app._tick()
            await settle(pilot, group="refresh-store:claude")
            assert snap_of(app).accounts[0].usage.last_good["five_hour"]["pct"] == 80.0

            fake.normal_release.set()
            await settle(pilot, group="refresh-normal:claude")
            assert snap_of(app).accounts[0].usage.last_good["five_hour"]["pct"] == 80.0
            assert fake.fetch_sets == [None, set()]

    async def test_out_of_order_per_provider_application_stays_isolated(
        self, tmp_path
    ):
        claude_seed = make_account(
            1, active=True, email="claude-seed@example.com", entry=make_usage_at(100.0, 13.0)
        )
        codex_seed = make_account(
            1, active=True, email="codex-seed@example.com", entry=make_usage_at(200.0, 21.0)
        )
        claude = BlockingSnapshotSwitcher(claude_seed, claude_seed, tmp_path)
        codex = BlockingSnapshotSwitcher(codex_seed, codex_seed, tmp_path)
        # Let the mount-time pass seed both current snapshots before starting
        # the deliberately out-of-order overlapping second pass.
        claude.normal_release.set()
        codex.normal_release.set()
        app = make_app(claude, codex, manual_poll=True)
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            assert snap_of(app, "claude").accounts[0].email == "claude-seed@example.com"
            assert snap_of(app, "codex").accounts[0].email == "codex-seed@example.com"

            claude.normal_account = make_account(
                1,
                active=True,
                email="claude-late@example.com",
                entry=make_usage_at(300.0, 63.0),
            )
            codex.normal_account = make_account(
                1,
                active=True,
                email="codex-first@example.com",
                entry=make_usage_at(400.0, 81.0),
            )
            for fake in (claude, codex):
                fake.normal_started.clear()
                fake.normal_release.clear()
                fake.normal_done.clear()

            app._tick()
            await wait_event(claude.normal_started)
            await wait_event(codex.normal_started)
            codex.normal_release.set()
            await settle(pilot, group="refresh-normal:codex")
            assert snap_of(app, "codex").accounts[0].email == "codex-first@example.com"
            assert snap_of(app, "claude").accounts[0].email == "claude-seed@example.com"

            claude.normal_release.set()
            await settle(pilot, group="refresh-normal:claude")
            assert snap_of(app, "claude").accounts[0].email == "claude-late@example.com"
            assert snap_of(app, "claude").accounts[0].usage.last_good["five_hour"]["pct"] == 63.0
            assert snap_of(app, "codex").accounts[0].usage.last_good["five_hour"]["pct"] == 81.0

    async def test_codex_hang_does_not_stall_claude_repaint(self, tmp_path):
        claude_acc = make_account(
            1, active=True, email="repainted@example.com"
        )
        codex_acc = make_account(1, active=True, email="hung@example.com")
        claude = BlockingSnapshotSwitcher(claude_acc, claude_acc, tmp_path)
        codex = BlockingSnapshotSwitcher(codex_acc, codex_acc, tmp_path)
        app = make_app(claude, codex, manual_poll=True)
        async with app.run_test(size=(100, 40)) as pilot:
            await wait_event(claude.normal_started)
            await wait_event(codex.normal_started)
            claude.normal_release.set()
            await settle(pilot, group="refresh-normal:claude")
            assert snap_of(app, "claude").accounts[0].email == "repainted@example.com"
            assert snap_of(app, "codex") is None
            codex.normal_release.set()
            await wait_event(codex.normal_done)

    async def test_flash_is_per_provider_and_number(self, tmp_path):
        old = make_usage_at(100.0, pct=20.0)
        claude = FakeSwitcher([make_account(1, active=True, entry=old)], tmp_path)
        codex = FakeSwitcher([make_account(1, active=True, entry=old)], tmp_path)
        app = make_app(claude, codex)
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            await pilot.press("w")
            await pilot.pause()
            current = snap_of(app, "claude")
            advanced = dataclasses.replace(
                current,
                accounts=(
                    dataclasses.replace(
                        current.accounts[0], usage=make_usage_at(200.0, pct=90.0)
                    ),
                ),
            )
            app._apply_snapshot(
                "claude",
                app._applied_generation["claude"] + 1,
                "normal",
                advanced,
            )
            await pilot.pause()
            from ccswap.tui.widgets import AccountItem

            flashed = {
                (item.provider, item.number): item.has_class("flash")
                for item in app.screen.query(AccountItem)
            }
            assert flashed == {("claude", "1"): True, ("codex", "1"): False}

    async def test_late_normal_can_advance_usage_after_store_repaint(self, tmp_path):
        normal = make_account(1, active=True, entry=make_usage_at(200.0, pct=80.0))
        store = make_account(1, active=True, entry=make_usage_at(100.0, pct=10.0))
        fake = BlockingSnapshotSwitcher(normal, store, tmp_path)
        app = make_app(fake, manual_poll=True)

        async with app.run_test(size=(100, 40)) as pilot:
            await wait_event(fake.normal_started)
            app._tick()
            await settle(pilot, group="refresh-store:claude")
            assert snap_of(app).accounts[0].usage.last_good["five_hour"]["pct"] == 10.0

            fake.normal_release.set()
            await settle(pilot, group="refresh-normal:claude")
            assert snap_of(app).accounts[0].usage.last_good["five_hour"]["pct"] == 80.0

    async def test_repeated_ticks_keep_store_lane_single_flight(self, tmp_path):
        normal = make_account(1, active=True, entry=make_usage_at(100.0, pct=10.0))
        store = make_account(1, active=True, entry=make_usage_at(200.0, pct=80.0))
        fake = BlockingSnapshotSwitcher(normal, store, tmp_path)
        fake.block_store = True
        app = make_app(fake, manual_poll=True)

        async with app.run_test(size=(100, 40)):
            await wait_event(fake.normal_started)
            app._tick()
            await wait_event(fake.store_started)
            app._tick()
            app._tick()
            assert fake.fetch_sets == [None, set()]
            fake.store_release.set()
            fake.normal_release.set()
            await wait_event(fake.store_done)
            await wait_event(fake.normal_done)

    async def test_store_only_mode_launches_only_store_lane(self, tmp_path):
        fake = self._fake(tmp_path)
        app = make_app(fake, manual_poll=True)
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            fake.fetch_sets.clear()
            app.set_store_only("claude", True)
            await settle(pilot)
            assert fake.fetch_sets == [set()]


    async def test_watch_title_shows_snapshot_age_and_long_refresh(self, tmp_path):
        app = make_app(self._fake(tmp_path))
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            await pilot.press("w")
            await pilot.pause()
            from textual.widgets import Static

            title = app.screen.query_one("#list-title", Static)
            # Fresh snapshots stay quiet; the age note is a staleness alarm.
            assert "snapshot" not in title.render().plain
            app.snapshots = {
                **app.snapshots,
                "claude": dataclasses.replace(
                    snap_of(app),
                    taken_at=time.time() - app.SNAPSHOT_AGE_NOTE_S - 1.0,
                ),
            }
            app._update_refresh_status()
            await pilot.pause()
            assert "snapshot 1m ago" in title.render().plain
            app._normal_refreshing["claude"] = True
            app._normal_started_at["claude"] = time.time() - app.POLL_INTERVAL_S - 1.0
            app._update_refresh_status()
            await pilot.pause()
            assert "refreshing" in title.render().plain

    async def test_polls_leave_an_unchanged_provider_alone(self, tmp_path, monkeypatch):
        fake = self._fake(tmp_path)
        fake.stamp = 1
        fake.snapshot_stamp = lambda: fake.stamp
        fake.snapshot_due_at = lambda snapshot, *, store_only: time.time() + 3600
        app = make_app(fake, manual_poll=True)
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            passes = len(fake.fetch_sets)
            for _ in range(3):
                app._poll()
                await settle(pilot)
            assert len(fake.fetch_sets) == passes
            # Nothing new to read is not an old snapshot: no staleness alarm.
            real = time.time
            monkeypatch.setattr(time, "time", lambda: real() + 2 * app.SNAPSHOT_AGE_NOTE_S)
            app._poll()
            app._update_refresh_status()
            assert "Claude snapshot" not in app.refresh_status
            fake.stamp = 2
            app._poll()
            await settle(pilot)
            assert len(fake.fetch_sets) == passes + 1

    async def test_a_pass_that_found_nothing_new_draws_nothing(self, tmp_path, monkeypatch):
        from ccswap.tui import overview

        def account(pct):
            return make_account(1, active=True, entry=make_usage_at(1000.0, pct=pct))

        now = [1300.0]
        monkeypatch.setattr(overview, "clock", lambda: now[0])
        fake = FakeSwitcher([account(10.0)], tmp_path)
        app = make_app(fake, manual_poll=True)
        async with app.run_test(size=(140, 40)) as pilot:
            await settle(pilot)
            published, drawn = [], []
            app.watch(app, "snapshots", lambda snaps: published.append(snaps), init=False)
            panel = app.screen.query_one("#accounts-panel")
            claude = panel.query_one("#panel-claude", overview.ProviderPanel)
            refresh = claude.refresh
            monkeypatch.setattr(
                claude, "refresh", lambda *a, **k: drawn.append(claude.text().plain) or refresh(*a, **k))
            before = snap_of(app).taken_at
            app.request_refresh("claude")
            await settle(pilot)
            assert snap_of(app).taken_at > before
            assert published == [] and drawn == []
            panel._sync(repaint=False)  # the panel's own timer, same minute
            assert drawn == []
            now[0] += 120.0
            panel._sync(repaint=False)
            assert len(drawn) == 1 and "7m ago" in drawn[0]
            fake._accounts = [account(20.0)]
            app.request_refresh("claude")
            await settle(pilot)
            assert len(published) == 1 and "20%" in drawn[-1]

    async def test_reading_age_moves_without_a_new_snapshot(self, tmp_path, monkeypatch):
        from ccswap.tui import overview

        now = time.time()
        fake = FakeSwitcher(
            [make_account(1, active=True, entry=make_usage_at(now - 300.0))], tmp_path)
        app = make_app(fake, manual_poll=True)
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            panel = app.screen.query(overview.ProviderPanel).first()
            monkeypatch.setattr(overview, "clock", lambda: now)
            assert "5m ago" in panel.render().plain
            monkeypatch.setattr(overview, "clock", lambda: now + 120.0)
            assert "7m ago" in panel.render().plain


def fake_calls(app) -> list[tuple]:
    return app.switcher_for("claude").calls



class _FakeEngine:
    """Stands in for AutoSwitchEngine: records construction, blocks until stop."""

    instances: list["_FakeEngine"] = []

    def __init__(self, switcher, settings, on_event, *, dry_run=False, **kwargs):
        self.switcher = switcher
        self.settings = settings
        self.on_event = on_event
        self.dry_run = dry_run
        self.stopped = False
        self.applied_thresholds: list[float] = []
        self.wakes = 0
        self._stop = threading.Event()
        _FakeEngine.instances.append(self)

    def run_loop(self) -> int:
        self.on_event(NoSwitchEvent(reason="cooldown"))
        self._stop.wait(30)
        return 0

    def stop(self) -> None:
        self.stopped = True
        self._stop.set()

    def apply_threshold(self, threshold: float) -> None:
        self.settings = dataclasses.replace(self.settings, threshold=threshold)
        self.applied_thresholds.append(threshold)

    def apply_gates(self, settings) -> None:
        self.settings = settings

    def wake(self) -> None:
        self.wakes += 1


@pytest.fixture
def fake_engine(monkeypatch):
    _FakeEngine.instances = []
    monkeypatch.setattr(
        "ccswap.tui.autoview.AutoSwitchEngine", _FakeEngine
    )
    monkeypatch.setattr(
        "ccswap.tui.autoview.CodexAutoSwitchEngine", _FakeEngine
    )
    return _FakeEngine


@pytest.mark.asyncio
class TestAutoScreen:
    async def test_providers_it_does_not_show_wait_until_it_closes(
        self, tmp_path, fake_engine
    ):
        def polled(accounts):
            fake = FakeSwitcher(accounts, tmp_path)
            fake.stamp = 1
            fake.snapshot_stamp = lambda: fake.stamp
            fake.snapshot_due_at = lambda snapshot, *, store_only: 0.0  # always due
            return fake

        claude, codex = polled([make_account(1, active=True)]), polled([make_account(1, active=True)])
        app = make_app(claude, codex, manual_poll=True)
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            app.open_auto("claude")
            await settle(pilot)
            shown, hidden = len(claude.fetch_sets), len(codex.fetch_sets)
            app._poll()
            await settle(pilot)
            assert len(claude.fetch_sets) == shown + 1
            assert len(codex.fetch_sets) == hidden
            assert codex.fetch_sets  # read once at the start all the same
            codex.stamp = 2
            app._poll()
            await settle(pilot)
            assert len(codex.fetch_sets) == hidden
            await pilot.press("escape")
            await settle(pilot)
            assert len(codex.fetch_sets) == hidden + 1

    async def _open(self, pilot):
        await settle(pilot)
        await pilot.press("g")
        await pilot.pause()

    async def test_the_auto_flag_opens_the_view_and_starts_live(
        self, tmp_path, fake_engine
    ):
        """Both halves in one: `--auto` must SHOW the auto view (not merely
        construct it and never push it) and the engine it starts must be LIVE."""
        from textual.widgets import Static

        from ccswap.tui.app import CswapApp
        from ccswap.tui.autoview import AutoScreen

        fake = FakeSwitcher([make_account(1, active=True)], tmp_path)
        app = CswapApp(fake, start="auto")
        async with app.run_test(size=(100, 40)) as pilot:
            await pilot.pause(0)  # `pause()` waits for cpu idle, about 0.1 s
            assert isinstance(app.screen, AutoScreen)
            assert fake_engine.instances, "no engine was constructed"
            assert fake_engine.instances[-1].dry_run is False, (
                "--auto did not start a LIVE engine"
            )
            badge = app.screen.query_one("#mode-badge", Static)
            assert badge.render().plain.strip() == "LIVE"

    async def test_opens_in_dry_run_and_store_only(self, tmp_path, fake_engine):
        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await self._open(pilot)
            from ccswap.tui.autoview import AutoScreen

            assert isinstance(app.screen, AutoScreen)
            assert len(fake_engine.instances) == 1
            assert fake_engine.instances[0].dry_run is True
            assert app._store_only["claude"] is True
            # engine event reaches the log via call_from_thread, after LOG_DELAY_S
            from textual.widgets import RichLog

            log = app.screen.query_one("#event-log", RichLog)
            await until(pilot, lambda: len(log.lines) > 0)

    async def test_an_engine_refused_by_another_shows_stopped(
        self, tmp_path, fake_engine, monkeypatch
    ):
        from ccswap.exceptions import LockError

        def refuse(self):
            raise LockError("Another Claude auto-switch is already running (process 7).")

        monkeypatch.setattr(fake_engine, "run_loop", refuse)
        app = make_app(FakeSwitcher([make_account(1, active=True)], tmp_path))
        async with app.run_test(size=(100, 40)) as pilot:
            await self._open(pilot)
            await settle(pilot)
            assert app.screen._engine is None
            assert "STOPPED" in str(app.screen.query_one("#mode-badge").render())
            # `l` watches again in dry run (and the engine is refused again here).
            before = len(fake_engine.instances)
            await pilot.press("l")
            await settle(pilot)
            assert len(fake_engine.instances) == before + 1
            assert fake_engine.instances[-1].dry_run is True

    async def test_auto_view_store_only_is_scoped(self, tmp_path, fake_engine):
        claude = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        codex = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(claude, codex)
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            claude.fetch_sets.clear()
            codex.fetch_sets.clear()
            await pilot.press("g")  # hidden binding uses remembered Claude default
            await settle(pilot)
            assert app._store_only == {
                "claude": True,
                "codex": False,
                "agy": False,
                "opencode-ultra": False,
                "grok": False,
            }
            assert claude.fetch_sets and claude.fetch_sets[-1] == set()
            assert codex.fetch_sets and codex.fetch_sets[-1] is None

    async def test_codex_provider_opens_its_auto_switch_engine(
        self, tmp_path, fake_engine
    ):
        claude = FakeSwitcher([make_account(1, active=True)], tmp_path)
        codex = FakeSwitcher([make_account(7, active=True)], tmp_path)
        app = make_app(claude, codex)
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            await menu_select(pilot, "auto")
            await menu_select(pilot, "auto:codex")
            await pilot.pause()

            from ccswap.tui.autoview import AutoScreen

            assert isinstance(app.screen, AutoScreen)
            assert fake_engine.instances[-1].switcher is codex

    @pytest.mark.parametrize("provider", ["claude", "codex"])
    async def test_s_toggles_strategy_saves_and_wakes_engine(
        self, tmp_path, fake_engine, provider
    ):
        from ccswap.settings import load_settings
        from ccswap.tui.autoview import AutoScreen

        claude = FakeSwitcher([make_account(1, active=True)], tmp_path)
        codex = FakeSwitcher([make_account(7, active=True)], tmp_path)
        app = make_app(claude, codex)
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            app.open_auto(provider)
            await pilot.pause()
            assert isinstance(app.screen, AutoScreen)
            engine = fake_engine.instances[-1]
            summary = lambda: app.screen.query_one("#auto-summary").render().plain
            assert "strategy Best" in summary()
            await pilot.press("s")
            await pilot.pause()
            assert load_settings(tmp_path).strategy == "consume-first"
            assert engine.settings.strategy == "consume-first"
            assert engine.wakes == 1
            assert "strategy Consume first" in summary()
            log = "\n".join(l.text for l in app.screen.query_one("#event-log").lines)
            assert "strategy → consume-first (saved)" in log
            await pilot.press("s")
            await pilot.pause()
            assert load_settings(tmp_path).strategy == "best"
            assert engine.wakes == 2

    async def test_codex_threshold_arrows_do_not_raise(self, tmp_path, monkeypatch):
        """Regression: the real Codex engine lacked wake/apply_* (t then ←/→)."""
        from ccswap.codex_autoswitch import CodexAutoSwitchEngine
        from ccswap.tui.autoview import AutoScreen

        class Idle(CodexAutoSwitchEngine):
            def run_loop(self):
                self._stop.wait(30)
                return 0

        monkeypatch.setattr("ccswap.tui.autoview.CodexAutoSwitchEngine", Idle)
        claude = FakeSwitcher([make_account(1, active=True)], tmp_path)
        codex = FakeSwitcher([make_account(7, active=True)], tmp_path)
        app = make_app(claude, codex)
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            app.open_auto("codex")
            await pilot.pause()
            assert isinstance(app.screen, AutoScreen)
            auto = app.screen
            before = auto._settings.threshold
            await pilot.press("t", "left", "right", "right")
            await pilot.pause()
            assert auto._settings.threshold == before + 1
            await pilot.press("escape", "s")
            await pilot.pause()
            assert auto._settings.strategy == "consume-first"
            await pilot.press("escape")
            await pilot.pause()

    async def test_go_live_requires_confirmation(self, tmp_path, fake_engine):
        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await self._open(pilot)
            await pilot.press("l")
            await pilot.pause()
            from ccswap.tui.modals import ConfirmModal

            assert isinstance(app.screen, ConfirmModal)
            await pilot.press("y")
            await settle(pilot)
            assert len(fake_engine.instances) == 2
            assert fake_engine.instances[0].stopped is True
            assert fake_engine.instances[1].dry_run is False

    async def test_back_stops_engine_and_restores_fetching(
        self, tmp_path, fake_engine
    ):
        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await self._open(pilot)
            await pilot.press("escape")
            await settle(pilot)
            from ccswap.tui.dashboard import DashboardScreen

            assert isinstance(app.screen, DashboardScreen)
            assert fake_engine.instances[0].stopped is True
            assert app._store_only["claude"] is False

    async def test_threshold_adjust_is_session_only(self, tmp_path, fake_engine):
        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await self._open(pilot)
            screen = app.screen
            assert app.threshold_pct == 90.0  # mount syncs to the file value
            await pilot.press("right")  # inert outside adjust mode
            await pilot.pause()
            assert screen._settings.threshold == 90.0
            await pilot.press("t", "right", "right", "right")
            await pilot.pause()
            assert screen._settings.threshold == 93.0
            assert app.threshold_pct == 93.0
            engine = fake_engine.instances[0]
            assert engine.applied_thresholds == [91.0, 92.0, 93.0]
            from textual.widgets import Static

            summary = screen.query_one("#auto-summary", Static)
            assert "threshold 93% (session)" in summary.render().plain
            await pilot.press("enter")
            await pilot.pause()
            assert engine.wakes == 1  # one forced tick on leaving the mode
            # the override lives in memory only — nothing was persisted
            assert not (tmp_path / "settings.json").exists()
            # a dry↔live restart rebuilds the engine from the adjusted copy
            await pilot.press("l")
            await pilot.pause()
            await pilot.press("y")
            await settle(pilot)
            assert fake_engine.instances[1].settings.threshold == 93.0
            await pilot.press("escape")
            await settle(pilot)
            # leaving the screen reverts the tick and unpins poll planning
            assert app.threshold_pct == 90.0
            assert fake._poll_inputs_override is None

    async def test_threshold_adjust_escape_exits_mode_not_screen(
        self, tmp_path, fake_engine
    ):
        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await self._open(pilot)
            from ccswap.tui.autoview import AutoScreen

            await pilot.press("t")
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()
            assert isinstance(app.screen, AutoScreen)
            # no net change → no forced tick
            assert fake_engine.instances[0].wakes == 0
            await pilot.press("escape")
            await settle(pilot)
            from ccswap.tui.dashboard import DashboardScreen

            assert isinstance(app.screen, DashboardScreen)

    async def test_threshold_clamps_and_keeps_meaningful_decimals(
        self, tmp_path, fake_engine
    ):
        import json as _json

        (tmp_path / "settings.json").write_text(_json.dumps({
            "schemaVersion": 1, "autoswitch": {"threshold": 99.0},
        }))
        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await self._open(pilot)
            screen = app.screen
            await pilot.press("t", "right", "right")
            await pilot.pause()
            assert screen._settings.threshold == 99.9  # spec's upper bound
            from textual.widgets import Static

            summary = screen.query_one("#auto-summary", Static)
            # never a lying "100%"
            assert "threshold 99.9% (session)" in summary.render().plain
            screen.action_threshold_step(-60.0)
            await pilot.pause()
            assert screen._settings.threshold == 40.0  # spec's lower bound

    async def test_adjust_popup_steps_each_gate(self, tmp_path, fake_engine):
        import json as _json

        (tmp_path / "settings.json").write_text(_json.dumps({
            "schemaVersion": 1,
            "autoswitch": {"modelThresholds": "Opus=60"},
        }))
        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await self._open(pilot)
            screen = app.screen
            await pilot.press("t")
            await pilot.pause()
            from textual.widgets import Static

            from ccswap.tui.autoview import ThresholdAdjustModal

            assert isinstance(app.screen, ThresholdAdjustModal)
            body = app.screen.query_one("#adjust-body", Static).render().plain
            assert "▸ threshold" in body
            assert "inherit (90%)" in body
            # ↓ selects 5h; → leaves inherit and saves 91. Opus stays put.
            await pilot.press("down", "right")
            await pilot.pause()
            assert screen._settings.threshold_5h == 91.0
            assert screen._settings.threshold == 90.0
            saved = _json.loads((tmp_path / "settings.json").read_text())
            assert saved["autoswitch"]["threshold5h"] == 91.0
            assert saved["autoswitch"]["modelThresholds"] == "Opus=60"
            await pilot.press("down", "left")  # 7d → 89
            await pilot.pause()
            assert screen._settings.threshold_7d == 89.0
            await pilot.press("down", "right")  # Fable → 91, Opus kept
            await pilot.pause()
            assert screen._settings.model_thresholds == "Opus=60,Fable=91"
            await pilot.press("backspace")  # Fable back to inherit
            await pilot.pause()
            assert screen._settings.model_thresholds == "Opus=60"
            body = app.screen.query_one("#adjust-body", Static).render().plain
            assert "▸ Fable" in body
            assert "inherit (90%)" in body
            await pilot.press("enter")
            await pilot.pause()
            from ccswap.tui.autoview import AutoScreen

            assert isinstance(app.screen, AutoScreen)
            assert fake_engine.instances[0].wakes == 1
            # the shared line was never written; only the gates were
            saved = _json.loads((tmp_path / "settings.json").read_text())
            assert "threshold" not in saved["autoswitch"]

    async def test_codex_summary_shows_codex_threshold_once_set(
        self, tmp_path, fake_engine
    ):
        import json as _json

        from textual.widgets import Static

        (tmp_path / "settings.json").write_text(_json.dumps({
            "schemaVersion": 1,
            "autoswitch": {"threshold7d": 98, "codexThreshold": 80},
        }))
        claude = FakeSwitcher([make_account(1, active=True)], tmp_path)
        codex = FakeSwitcher([make_account(7, active=True)], tmp_path)
        app = make_app(claude, codex)
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            await menu_select(pilot, "auto")
            await menu_select(pilot, "auto:codex")
            await pilot.pause()
            summary = app.screen.query_one("#auto-summary", Static).render().plain
            assert "7d 80%" in summary and "98" not in summary

    async def test_summary_leads_with_the_snapshot_age(self, tmp_path, fake_engine):
        """At 80 columns the header has no room for the note."""
        from textual.widgets import Static

        fake = FakeSwitcher([make_account(1, active=True), make_account(2)], tmp_path)
        app = make_app(fake)
        async with app.run_test(size=(80, 40)) as pilot:
            await self._open(pilot)
            await settle(pilot)
            summary = app.screen.query_one("#auto-summary", Static)
            assert "snapshot" not in summary.render().plain
            app.snapshots = {
                **app.snapshots,
                "claude": dataclasses.replace(
                    snap_of(app), taken_at=time.time() - app.SNAPSHOT_AGE_NOTE_S - 1.0
                ),
            }
            app._update_refresh_status()
            await pilot.pause()
            assert summary.render().plain.startswith(
                "Claude Code snapshot 1m ago · auto-switch"
            )

    async def test_candidates_show_the_spend_of_a_budget_only_account(
        self, tmp_path, fake_engine
    ):
        from textual.widgets import Static

        spend = {"used": 95.0, "limit": 100.0, "pct": 95.0, "currency": "USD"}
        fake = FakeSwitcher(
            [
                make_account(1, active=True),
                make_account(2, entry=make_entry(None, None, spend=spend)),
                make_account(3, entry=make_entry(42.0, 10.0, spend=spend)),
            ],
            tmp_path,
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await self._open(pilot)
            await settle(pilot)
            plain = app.screen.query_one("#candidates", Static).render().plain
            rows = plain.splitlines()[1:]
            # Ranked last, as an account without a usage window is.
            assert "user3@example.com" in rows[0] and "$$" not in rows[0]
            assert rows[1].endswith("user2@example.com  $$ 95%")

    async def test_candidates_follow_the_clock_without_a_new_snapshot(
        self, tmp_path, fake_engine, monkeypatch
    ):
        from textual.widgets import Static

        from ccswap.tui import autoview, overview

        now, passed = [1000.0], []
        monkeypatch.setattr(overview, "clock", lambda: now[0])
        monkeypatch.setattr(
            autoview, "window_reset_passed", lambda window: window in passed)
        interval = autoview.AutoScreen.set_interval
        monkeypatch.setattr(
            autoview.AutoScreen, "set_interval",
            lambda self, seconds, *a, **k: interval(self, min(seconds, 0.05), *a, **k))
        limit = {"pct": 90.0, "resets_at": _iso_in(7200)}
        spend = {"used": 95.0, "limit": 100.0, "pct": 95.0, "currency": "USD"}
        fake = FakeSwitcher(
            [
                make_account(1, active=True),
                make_account(2, entry=UsageEntry(
                    last_good={"five_hour": limit}, fetched_at=1000.0, age_s=0.0)),
                make_account(3, entry=UsageEntry(
                    last_good={"spend": spend}, fetched_at=1000.0, age_s=0.0)),
            ],
            tmp_path,
        )
        app = make_app(fake, manual_poll=True)
        async with app.run_test(size=(100, 40)) as pilot:
            await self._open(pilot)
            await settle(pilot)
            published = []
            app.watch(app, "snapshots", lambda _s: published.append(1), init=False)

            def drawn():
                return app.screen.query_one("#candidates", Static).content

            assert "user2@example.com   90%" in drawn().plain
            assert not any("dim" in str(span.style) for span in drawn().spans)
            passed.append(limit)
            await until(pilot, lambda: "user2@example.com  usage unknown" in drawn().plain)
            now[0] += 600.0  # the spend figure is now too old to trust: dimmed
            await until(pilot, lambda: any("dim" in str(span.style) for span in drawn().spans))
            assert published == []

    async def test_candidates_ranked_by_headroom(self, tmp_path, fake_engine):
        fake = FakeSwitcher(
            [
                make_account(1, active=True, entry=make_entry(91.0, 20.0)),
                make_account(2, entry=make_entry(80.0, 10.0)),
                make_account(3, entry=make_entry(15.0, 5.0)),
            ],
            tmp_path,
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await self._open(pilot)
            await settle(pilot)
            from textual.widgets import Static

            plain = app.screen.query_one("#candidates", Static).render().plain
            assert plain.index("user3@example.com") < plain.index(
                "user2@example.com"
            )

    async def test_candidates_apply_weekly_caps(self, tmp_path, fake_engine):
        import json as _json

        (tmp_path / "settings.json").write_text(_json.dumps({
            "schemaVersion": 1, "autoswitch": {"weeklyCaps": "3=10"},
        }))
        fake = FakeSwitcher(
            [
                make_account(1, active=True, entry=make_entry(91.0, 20.0)),
                make_account(2, entry=make_entry(40.0, 10.0)),
                make_account(3, entry=make_entry(15.0, 9.0)),  # 9 of 10: 90%
            ],
            tmp_path,
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await self._open(pilot)
            await settle(pilot)
            from textual.widgets import Static

            plain = app.screen.query_one("#candidates", Static).render().plain
            assert plain.index("user2@example.com") < plain.index("user3@example.com")

    async def test_codex_candidates_follow_the_codex_weekly_gate(self, tmp_path, fake_engine):
        import json as _json

        from textual.widgets import Static

        (tmp_path / "settings.json").write_text(_json.dumps({
            "schemaVersion": 1, "autoswitch": {"threshold": 90, "codexThreshold": 80},
        }))

        def codex_entry(pct5: float, weekly: float) -> UsageEntry:
            return UsageEntry(
                last_good={"five_hour": {"pct": pct5}, "weekly": {"pct": weekly}},
                fetched_at=time.time() - 5, age_s=5.0,
            )

        claude = FakeSwitcher([make_account(1, active=True)], tmp_path)
        codex = FakeSwitcher([
            make_account(7, active=True, entry=codex_entry(95, 50)),
            make_account(8, entry=codex_entry(10, 75)),  # 5 points under its 80% gate
            make_account(9, entry=codex_entry(80, 10)),  # 10 points under the 90% gate
        ], tmp_path)
        app = make_app(claude, codex)
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            await menu_select(pilot, "auto")
            await menu_select(pilot, "auto:codex")
            await settle(pilot)
            plain = app.screen.query_one("#candidates", Static).render().plain
            assert plain.index("user9@example.com") < plain.index("user8@example.com")

    async def test_candidates_demote_and_mark_disabled_accounts(
        self, tmp_path, fake_engine
    ):
        """The engine never picks a disabled slot: rank it last and say why,
        however much headroom it has."""
        fake = FakeSwitcher(
            [
                make_account(1, active=True, entry=make_entry(91.0, 20.0)),
                make_account(2, entry=make_entry(5.0, 5.0), disabled=True),
                make_account(3, entry=make_entry(50.0, 10.0)),
            ],
            tmp_path,
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await self._open(pilot)
            await settle(pilot)
            from textual.widgets import Static

            plain = app.screen.query_one("#candidates", Static).render().plain
            assert plain.index("user3@example.com") < plain.index(
                "user2@example.com"
            )
            assert "(disabled)" in plain

    async def test_candidates_ranking_honors_configured_model(
        self, tmp_path, fake_engine
    ):
        """The 'Next best' ranking must use the same window set as the
        engine: with autoswitch.model set, a Fable-bound account ranks by
        its Fable pct, not its roomy 5h."""
        import json as _json

        (tmp_path / "settings.json").write_text(_json.dumps({
            "schemaVersion": 1, "autoswitch": {"model": "Fable"},
        }))
        fake = FakeSwitcher(
            [
                make_account(1, active=True, entry=make_entry(91.0, 20.0)),
                make_account(
                    2, entry=make_entry(10.0, 5.0, scoped=[("Fable", 95.0)])
                ),
                make_account(
                    3, entry=make_entry(50.0, 5.0, scoped=[("Fable", 20.0)])
                ),
            ],
            tmp_path,
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await self._open(pilot)
            await settle(pilot)
            from textual.widgets import Static

            plain = app.screen.query_one("#candidates", Static).render().plain
            # On 5h alone #2 (10% used) would rank first; Fable 95% binds it
            # below #3 (50% binding).
            assert plain.index("user3@example.com") < plain.index(
                "user2@example.com"
            )

    async def test_candidates_ranking_honors_configured_windows(
        self, tmp_path, fake_engine
    ):
        """The 'Next best' ranking must use the same window set as the
        engine: with autoswitch.windows=5h, an account's 7d pct must not
        bind the ranking, same as `_headroom_by_account` in the engine."""
        import json as _json

        (tmp_path / "settings.json").write_text(_json.dumps({
            "schemaVersion": 1, "autoswitch": {"windows": "5h"},
        }))
        fake = FakeSwitcher(
            [
                make_account(1, active=True, entry=make_entry(91.0, 20.0)),
                make_account(2, entry=make_entry(20.0, 95.0)),
                make_account(3, entry=make_entry(50.0, 30.0)),
            ],
            tmp_path,
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await self._open(pilot)
            await settle(pilot)
            from textual.widgets import Static

            plain = app.screen.query_one("#candidates", Static).render().plain
            # On the full 5h/7d view #2's 95% 7d would bind it worst (below
            # #3); scoped to 5h alone (autoswitch.windows=5h) its 20% ranks
            # it ahead of #3's 50%.
            assert plain.index("user2@example.com") < plain.index(
                "user3@example.com"
            )


class TestEventText:
    def test_switch_event_styling_and_content(self):
        event = SwitchEvent(
            trigger="proactive",
            from_ref={"number": 1, "email": "a@x.com"},
            to_ref={"number": 2, "email": "b@x.com"},
        )
        from ccswap.tui.autoview import event_text

        assert event.human() in event_text(event).plain

    def test_event_text_uses_light_accent_for_switch(self):
        from ccswap.tui.autoview import event_text
        from ccswap.tui.theme import ACCENT_LIGHT, CSWAP_LIGHT, Palette

        event = SwitchEvent(
            trigger="proactive",
            from_ref={"number": 1, "email": "a@x.com"},
            to_ref={"number": 2, "email": "b@x.com"},
        )
        text = event_text(event, palette=Palette.from_theme(CSWAP_LIGHT))
        assert any(ACCENT_LIGHT in str(s.style) for s in text.spans)

    def test_event_text_masks_mailboxes(self):
        from ccswap.autoswitch import QuarantineEvent
        from ccswap.tui.autoview import event_text

        event = QuarantineEvent(
            number="2", email="secret@example.com", reason="invalid_grant"
        )
        assert "secret@example.com" in event_text(event).plain
        masked = event_text(event, mask=True).plain
        assert "secret@example.com" not in masked
        assert "s•••t@e•••.com" in masked


@pytest.mark.asyncio
class TestMaskToggle:
    async def test_footer_shows_state_and_m_toggles_it(self, tmp_path):
        app = make_app(
            FakeSwitcher(
                [make_account(1, active=True, email="alice@acme.com", alias="dev")],
                tmp_path,
            )
        )
        async with app.run_test(size=(120, 36)) as pilot:
            await settle(pilot)
            from ccswap.tui.widgets import AccountsPanel

            assert "Mask off" in await footer_after(pilot)
            assert "alice@acme.com" in app.screen.query_one(AccountsPanel).render_text().plain
            await pilot.press("m")
            await settle(pilot)
            assert "Mask on" in await footer_after(pilot)
            assert "Mask off" not in footer_labels(app.screen)
            plain = app.screen.query_one(AccountsPanel).render_text().plain
            assert "alice@acme.com" not in plain
            assert "dev (a•••e@a•••.com)" in plain
            assert json.loads((tmp_path / "settings.json").read_text())["ui"]["mask"] is True

            await pilot.press("w")
            from textual.widgets import Static

            assert "Mask on" in await footer_after(pilot)
            assert "masked" in app.screen.query_one("#list-title", Static).render().plain
            await pilot.press("m")
            await pilot.pause()
            assert "Mask off" in await footer_after(pilot)
            assert "masked" not in app.screen.query_one("#list-title", Static).render().plain

    async def test_saved_mask_starts_on_in_the_footer(self, tmp_path):
        (tmp_path / "settings.json").write_text(json.dumps({"ui": {"mask": True}}))
        app = make_app(
            FakeSwitcher([make_account(1, active=True, email="alice@acme.com")], tmp_path),
            start="watch",
        )
        async with app.run_test(size=(120, 36)) as pilot:
            await settle(pilot)
            from ccswap.tui.widgets import AccountCard

            assert app.mask_accounts is True
            assert "Mask on" in footer_labels(app.screen)
            cards = "\n".join(card.render().plain for card in app.screen.query(AccountCard))
            assert "alice@acme.com" not in cards
            assert "a•••e@a•••.com" in cards

    async def test_m_rewrites_the_open_remove_menu(self, tmp_path):
        (tmp_path / "settings.json").write_text('{"ui": {"orgTag": "on"}}')
        app = make_app(
            FakeSwitcher(
                [
                    dataclasses.replace(
                        make_account(1, active=True, email="plain@example.com"),
                        org_name="Acme",
                    )
                ],
                tmp_path,
            )
        )
        async with app.run_test(size=(120, 36)) as pilot:
            await settle(pilot)
            from textual.widgets import ListView, Static

            from ccswap.tui.widgets import MenuItem

            await menu_select(pilot, "remove-menu")
            await pilot.press("m")
            await settle(pilot)
            labels = [
                item.query_one(Static).render().plain
                for item in app.screen.query_one("#menu", ListView).query(MenuItem)
            ]
            assert any("p•••n@e•••.com" in label for label in labels)
            assert any("[A•••]" in label for label in labels)
            assert not any("plain@example.com" in label for label in labels)
            assert "Mask on" in footer_labels(app.screen)

    async def test_events_of_one_tick_reach_the_log_together(self, tmp_path, fake_engine, monkeypatch):
        from textual.widgets import RichLog

        from ccswap.autoswitch import ErrorEvent, NoSwitchEvent
        from ccswap.tui import autoview

        monkeypatch.setattr(autoview, "LOG_DELAY_S", 0.05)
        app = make_app(FakeSwitcher([make_account(1, active=True)], tmp_path), manual_poll=True)
        async with app.run_test(size=(120, 36)) as pilot:
            await settle(pilot)
            app.open_auto("claude")
            await settle(pilot)
            screen = app.screen
            log = screen.query_one("#event-log", RichLog)
            await until(pilot, lambda: log.lines and not screen._log_unwritten)
            before, writes = len(log.lines), []
            write = screen._write_log_events
            monkeypatch.setattr(screen, "_write_log_events", lambda: writes.append(1) or write())
            screen._on_engine_event(NoSwitchEvent(reason="first"))
            screen._on_engine_event(NoSwitchEvent(reason="second"))
            assert len(log.lines) == before
            await until(pilot, lambda: len(log.lines) >= before + 2)
            assert writes == [1]
            lines = [strip.text for strip in log.lines[before:]]
            assert len(lines) == 2 and "first" in lines[0] and "second" in lines[1]
            screen._on_engine_event(NoSwitchEvent(reason="routine"))
            screen._on_engine_event(ErrorEvent(message="failure", transient=True))
            lines = [strip.text for strip in log.lines[before + 2:]]  # an error does not wait
            assert len(lines) == 2 and "routine" in lines[0] and "failure" in lines[1]
            # A note, and a redraw of the log, leave no event out and none twice.
            screen._on_engine_event(NoSwitchEvent(reason="third"))
            screen._log_note("note")
            screen._on_engine_event(NoSwitchEvent(reason="fourth"))
            screen._repaint_log()
            await pilot.pause(0.2)
            text = "\n".join(strip.text for strip in log.lines)
            assert [text.count(word) for word in ("first", "second", "third", "note", "fourth")] == [1] * 5
            assert text.index("third") < text.index("note") < text.index("fourth")

    async def test_text_of_the_same_height_is_painted_without_a_layout(self, tmp_path, monkeypatch):
        from ccswap.tui import overview

        now = [1300.0]
        monkeypatch.setattr(overview, "clock", lambda: now[0])
        fake = FakeSwitcher(
            [make_account(1, active=True, entry=make_usage_at(1000.0, pct=10.0))], tmp_path)
        app = make_app(fake, manual_poll=True)
        async with app.run_test(size=(140, 40)) as pilot:
            await settle(pilot)
            layouts = []
            layout = app.screen._refresh_layout
            monkeypatch.setattr(
                app.screen, "_refresh_layout", lambda *a, **k: layouts.append(1) or layout(*a, **k))
            panel = app.screen.query_one("#accounts-panel")

            def drawn():
                return "\n".join(
                    "".join(s.text for s in strip) for strip in app.screen._compositor.render_strips())

            for age in range(7, 27):  # the first ones can meet the last layouts of the start
                now[0] = 1000.0 + 60.0 * age
                layouts.clear()
                panel._sync(repaint=False)
                await pilot.pause(0.1)
                assert f"{age}m ago" in drawn()
                if not layouts:
                    break
            assert layouts == []
            fake._accounts.append(make_account(2, entry=make_usage_at(1000.0, pct=20.0)))
            app.request_refresh("claude")
            await settle(pilot)
            assert layouts and "20%" in drawn()

    async def test_auto_view_follows_the_footer_toggle(self, tmp_path, fake_engine):
        app = make_app(
            FakeSwitcher(
                [
                    make_account(1, active=True, email="active@acme.com"),
                    make_account(2, email="other@acme.com"),
                ],
                tmp_path,
            )
        )
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(pilot)
            await pilot.press("g")
            await settle(pilot)
            from textual.widgets import RichLog, Static

            from ccswap.autoswitch import QuarantineEvent

            await pilot.press("m")
            await until(pilot, lambda: "Mask on" in footer_labels(app.screen))
            plain = app.screen.query_one("#candidates", Static).render().plain
            summary = app.screen.query_one("#auto-summary", Static).render().plain
            assert "other@acme.com" not in plain
            assert "o•••r@a•••.com" in plain
            assert "masked" in summary
            app.screen._on_engine_event(
                QuarantineEvent(
                    number="2", email="other@acme.com", reason="invalid_grant"
                )
            )
            log = app.screen.query_one("#event-log", RichLog)
            logged = "\n".join(strip.text for strip in log.lines)
            assert "other@acme.com" not in logged
            assert "o•••r@a•••.com" in logged
            await pilot.press("m")
            await until(pilot, lambda: "Mask off" in footer_labels(app.screen))
            logged = "\n".join(strip.text for strip in log.lines)
            plain = app.screen.query_one("#candidates", Static).render().plain
            assert "other@acme.com" in plain
            assert "other@acme.com" in logged


# ---------------------------------------------------------------------------
# accounts_snapshot on the real switcher
# ---------------------------------------------------------------------------


class TestAccountsSnapshot:
    def test_one_pass_snapshot(self, temp_home, mock_claude_config):
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._init_sequence_file()
        data = switcher._get_sequence_data()
        data["sequence"] = [1, 2]
        data["accounts"] = {
            "1": {"email": "test@example.com", "uuid": "test-uuid-1234"},
            "2": {"email": "other@example.com", "uuid": "uuid-2"},
        }
        switcher._write_json(switcher.sequence_file, data)

        snap = switcher.accounts_snapshot(fetch=set())  # store-only: no network
        assert snap.active_number == "1"
        assert [acc.number for acc in snap.accounts] == ["1", "2"]
        active = snap.accounts[0]
        assert active.is_active and active.email == "test@example.com"
        assert all(acc.kind == "oauth" for acc in snap.accounts)
        # No stored credential backups: nothing is switchable, and usage is
        # sentinel'd rather than fetched.
        assert all(not acc.switchable for acc in snap.accounts)
        assert all(acc.usage.sentinel is not None for acc in snap.accounts)
        assert isinstance(snap.taken_at, float)


# ---------------------------------------------------------------------------
# CLI wiring
# ---------------------------------------------------------------------------


class TestBareInvocation:
    def test_bare_tty_launches_tui(self, monkeypatch, temp_home):
        import ccswap.cli as cli
        import ccswap.tui as tui

        launched = {}

        def fake_run(switcher, start="dashboard", mouse=True):
            launched["switcher"] = switcher
            launched["start"] = start
            launched["mouse"] = mouse
            return 0

        monkeypatch.setattr(sys, "argv", ["cswap"])
        monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
        monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(tui, "run", fake_run)
        with pytest.raises(SystemExit) as excinfo:
            cli.main()
        assert excinfo.value.code == 0
        assert "switcher" in launched
        assert launched["start"] == "dashboard"

    def test_bare_non_tty_keeps_usage_error(self, monkeypatch, temp_home):
        import ccswap.cli as cli

        monkeypatch.setattr(sys, "argv", ["cswap"])
        monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
        monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
        with pytest.raises(SystemExit) as excinfo:
            cli.main()
        assert excinfo.value.code == 2  # argparse usage error

    def test_cswap_watch_opens_tui_on_watch_page(self, monkeypatch, temp_home):
        import ccswap.cli as cli
        import ccswap.tui as tui

        launched = {}

        def fake_run(switcher, start="dashboard", mouse=True):
            launched["start"] = start
            launched["mouse"] = mouse
            return 0

        monkeypatch.setattr(sys, "argv", ["cswap", "watch"])
        monkeypatch.setattr(tui, "run", fake_run)
        with pytest.raises(SystemExit) as excinfo:
            cli.main()
        assert excinfo.value.code == 0
        assert launched["start"] == "watch"
        assert launched["mouse"] is True

    @pytest.mark.parametrize(
        "argv, tty, start",
        [
            (["--no-mouse"], True, "dashboard"),
            (["tui", "--no-mouse"], False, "dashboard"),
            (["watch", "--no-mouse"], False, "watch"),
            (["--no-mouse", "watch"], False, "watch"),
        ],
    )
    def test_no_mouse_reaches_the_tui(self, monkeypatch, temp_home, argv, tty, start):
        import ccswap.cli as cli
        import ccswap.tui as tui

        launched = {}

        def fake_run(switcher, start="dashboard", mouse=True):
            launched.update(start=start, mouse=mouse)
            return 0

        monkeypatch.setattr(sys, "argv", ["cswap", *argv])
        monkeypatch.setattr(sys.stdout, "isatty", lambda: tty)
        monkeypatch.setattr(sys.stdin, "isatty", lambda: tty)
        monkeypatch.setattr(tui, "run", fake_run)
        with pytest.raises(SystemExit) as excinfo:
            cli.main()
        assert excinfo.value.code == 0
        assert launched == {"start": start, "mouse": False}

    def test_run_passes_mouse_to_textual(self, monkeypatch):
        import ccswap.tui as tui
        from ccswap.tui.app import CswapApp

        seen = {}
        monkeypatch.setattr(CswapApp, "run", lambda self, **kw: seen.update(kw))
        monkeypatch.setattr("ccswap.appearance.detect_terminal_background", lambda: None)
        monkeypatch.setattr("ccswap.appearance.drain_stdin", lambda: None)
        monkeypatch.setattr(CswapApp, "__init__", lambda self, *a, **k: None)
        monkeypatch.setattr(CswapApp, "return_code", 0, raising=False)
        monkeypatch.setattr(CswapApp, "finish_exit", lambda self, notice=None: True)
        tui.run(object(), mouse=False)
        assert seen == {"mouse": False}


# ---------------------------------------------------------------------------
# Theme wiring
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestSettingsScreen:
    @pytest.mark.parametrize(
        "row, key, raw, press",
        [
            ("setting:theme", "ui.theme", "dark", "enter"),
            ("setting:theme", "ui.theme", "light", "left"),
            ("setting:view", "ui.view", "claude", "right"),
            ("setting:view", "ui.view", "grok", "left"),
            ("setting:mask", "ui.mask", "on", "enter"),
            ("setting:quota", "ui.quotaDisplay", "remaining", "enter"),
            ("setting:threshold", "autoswitch.threshold", "95.0", "enter"),
            ("setting:threshold", "autoswitch.threshold", "85.0", "left"),
            ("setting:threshold5h", "autoswitch.threshold5h", "40.0", "enter"),
            ("setting:threshold5h", "autoswitch.threshold5h", "95.0", "left"),
            ("setting:threshold7d", "autoswitch.threshold7d", "40.0", "right"),
            ("setting:fable", "autoswitch.modelThresholds", "Fable=40", "enter"),
            ("setting:strategy", "autoswitch.strategy", "consume-first", "enter"),
            ("setting:strategy", "autoswitch.strategy", "consume-first", "left"),
        ],
    )
    async def test_row_writes_what_config_set_writes(
        self, tmp_path, row, key, raw, press
    ):
        from ccswap.settings import set_setting
        from ccswap.tui.settings_screen import SettingsScreen
        from ccswap.tui.widgets import MenuItem

        expected_dir = tmp_path / "expected"
        expected_dir.mkdir()
        set_setting(expected_dir, key, raw)
        live = tmp_path / "live"
        live.mkdir()
        app = make_app(FakeSwitcher([make_account(1, active=True)], live))
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            await menu_select(pilot, "settings-menu")
            assert isinstance(app.screen, SettingsScreen)
            menu = app.screen.query_one("#menu", ListView)
            menu.index = next(
                i for i, m in enumerate(menu.query(MenuItem)) if m.action_id == row
            )
            await pilot.pause()
            if row == "setting:mask":  # on/off rows: Enter flips them, no edit mode
                await pilot.press("enter")
            else:  # Enter arms the row, the key steps it, Enter keeps it
                await pilot.press("enter", "right" if press == "enter" else press, "enter")
            await pilot.pause()
        assert (live / "settings.json").read_text() == (
            expected_dir / "settings.json"
        ).read_text()

    async def test_comma_opens_settings_and_escape_goes_back(self, tmp_path):
        from ccswap.tui.dashboard import DashboardScreen
        from ccswap.tui.settings_screen import SettingsScreen

        app = make_app(FakeSwitcher([make_account(1, active=True)], tmp_path))
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            await pilot.press("comma")
            await pilot.pause()
            assert isinstance(app.screen, SettingsScreen)
            await pilot.press("escape")
            await pilot.pause()
            assert isinstance(app.screen, DashboardScreen)

    async def test_unreadable_claude_state_shows_unavailable_not_checking(
        self, tmp_path
    ):
        from ccswap import claude_integration as ci

        def boom(key):
            raise OSError("no claude")

        app = make_app(FakeSwitcher([make_account(1, active=True)], tmp_path))
        with patch.object(ci, "is_enabled", side_effect=boom):
            async with app.run_test(size=(100, 32)) as pilot:
                await settle(pilot)
                await pilot.press("comma")
                await settle(pilot)
                values = setting_values(app.screen)
                assert values["claude:claude.statusline"] == "unavailable"
                assert values["claude:claude.mod"] == "unavailable"

    async def test_mask_key_relabels_the_open_settings_screen(self, tmp_path):
        app = make_app(FakeSwitcher([make_account(1, active=True)], tmp_path))
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            await pilot.press("comma")
            await pilot.pause()
            await pilot.press("m")
            await pilot.pause()
            assert setting_values(app.screen)["setting:mask"] == "on"


@pytest.mark.asyncio
class TestSettingsMenu:
    async def test_threshold_cycles_up_from_an_off_ladder_value(self, tmp_path):
        (tmp_path / "settings.json").write_text(
            json.dumps({"autoswitch": {"threshold": 87.5}})
        )
        fake = FakeSwitcher([make_account(1, active=True)], tmp_path)
        app = make_app(fake)
        async with app.run_test() as pilot:
            await settle(pilot)

            await menu_select(pilot, "settings-menu")
            assert setting_values(app.screen)["setting:threshold"] == "87.5%"
            await setting_step(pilot, "setting:threshold")
            assert app.threshold_pct == 90.0
            assert json.loads((tmp_path / "settings.json").read_text())["autoswitch"]["threshold"] == 90.0

    async def test_gate_rows_cycle_and_persist(self, tmp_path):
        (tmp_path / "settings.json").write_text(
            json.dumps({"autoswitch": {"modelThresholds": "Opus=60"}})
        )
        fake = FakeSwitcher([make_account(1, active=True)], tmp_path)
        app = make_app(fake)
        async with app.run_test() as pilot:
            await settle(pilot)

            await menu_select(pilot, "settings-menu")
            values = setting_values(app.screen)
            assert values["setting:threshold5h"] == "inherit (90%)"
            assert values["setting:threshold7d"] == "inherit (90%)"
            assert values["setting:fable"] == "inherit (90%)"

            await setting_step(pilot, "setting:threshold5h")
            await setting_step(pilot, "setting:threshold7d")
            await setting_step(pilot, "setting:fable")
            saved = json.loads((tmp_path / "settings.json").read_text())["autoswitch"]
            assert saved["threshold5h"] == 40.0
            assert saved["threshold7d"] == 40.0
            assert saved["modelThresholds"] == "Opus=60,Fable=40"

            # The last stop wraps back to inherit, and Opus stays.
            app._threshold_5h = 95.0
            app._model_thresholds = "Opus=60,Fable=95"
            await setting_step(pilot, "setting:threshold5h")
            await setting_step(pilot, "setting:fable")
            saved = json.loads((tmp_path / "settings.json").read_text())["autoswitch"]
            assert "threshold5h" not in saved
            assert saved["modelThresholds"] == "Opus=60"

    async def test_threshold_change_repaints_the_bar_tick_immediately(self, tmp_path):
        fake = FakeSwitcher([make_account(1, active=True)], tmp_path)
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            from ccswap.tui.widgets import AccountsPanel

            panel = app.screen.query_one(AccountsPanel)
            before = panel.render_text().plain
            with patch.object(panel, "refresh", wraps=panel.refresh) as refresh:
                app.apply_threshold(75.0)
                assert refresh.called
            after = panel.render_text().plain
            assert after.index("┃") < before.index("┃")

    async def test_cycling_row_stays_on_the_settings_menu(self, tmp_path):
        fake = FakeSwitcher([make_account(1, active=True)], tmp_path)
        app = make_app(fake)
        async with app.run_test() as pilot:
            await settle(pilot)
            from textual.widgets import ListView, Static
            from ccswap.tui.widgets import MenuItem

            await menu_select(pilot, "settings-menu")
            menu = app.screen.query_one("#menu", ListView)
            menu.index = 1  # Dashboard view: a non-zero settings row.
            await pilot.pause()
            await pilot.press("enter", "right")  # edit, step
            await pilot.pause()
            assert app.screen.query_one("#menu-title", Static).render().plain == "menu › settings"
            assert app._view == "claude"  # Combined → Claude Code
            menu = app.screen.query_one("#menu", ListView)
            assert menu.index == 1
            assert list(menu.query(MenuItem))[menu.index].action_id == "setting:view"
            assert setting_values(app.screen)["setting:view"] == "Claude Code"

            await pilot.press("right", "enter")
            await pilot.pause()
            assert app._view == "codex"  # Combined → Claude Code → Codex
            assert setting_values(app.screen)["setting:view"] == "Codex"


@pytest.mark.asyncio
class TestThemeWiring:
    async def test_mount_selects_light_theme_from_settings(self, tmp_path):
        (tmp_path / "settings.json").write_text(json.dumps({"ui": {"theme": "light"}}))
        fake = FakeSwitcher([make_account("1", active=True)], tmp_path)
        app = make_app(fake)
        async with app.run_test() as pilot:
            await settle(pilot)
            assert app.theme == "cswap-light"

    async def test_auto_setting_uses_detected_light(self, tmp_path):
        (tmp_path / "settings.json").write_text(json.dumps({"ui": {"theme": "auto"}}))
        fake = FakeSwitcher([make_account("1", active=True)], tmp_path)
        app = make_app(fake, detected="light")
        async with app.run_test() as pilot:
            await settle(pilot)
            assert app.theme == "cswap-light"

    async def test_auto_setting_no_detection_falls_back_to_dark(self, tmp_path):
        (tmp_path / "settings.json").write_text(json.dumps({"ui": {"theme": "auto"}}))
        fake = FakeSwitcher([make_account("1", active=True)], tmp_path)
        app = make_app(fake, detected=None)
        async with app.run_test() as pilot:
            await settle(pilot)
            assert app.theme == "cswap-dark"

    async def test_toggle_cycles_dark_light_auto(self, tmp_path):
        (tmp_path / "settings.json").write_text(json.dumps({"ui": {"theme": "dark"}}))
        fake = FakeSwitcher([make_account("1", active=True)], tmp_path)
        app = make_app(fake, detected="light")
        async with app.run_test() as pilot:
            await settle(pilot)
            assert app.theme == "cswap-dark"          # setting dark
            app.action_toggle_theme(); await pilot.pause()
            assert app.theme == "cswap-light"          # → light
            app.action_toggle_theme(); await pilot.pause()
            assert app.theme == "cswap-light"          # → auto, detected=light
            assert json.loads((tmp_path / "settings.json").read_text())["ui"]["theme"] == "auto"
            app.action_toggle_theme(); await pilot.pause()
            assert app.theme == "cswap-dark"           # → back to dark

    async def test_theme_menu_marks_current_and_applies(self, tmp_path):


        fake = FakeSwitcher([make_account("1", active=True)], tmp_path)
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            assert app._theme_name == "auto"  # default
            await menu_select(pilot, "settings-menu")
            assert setting_values(app.screen)["setting:theme"] == "auto"
            await setting_step(pilot, "setting:theme")  # auto → dark
            await setting_step(pilot, "setting:theme")  # dark → light
            assert app._theme_name == "light"
            assert app.theme == "cswap-light"
            assert json.loads((tmp_path / "settings.json").read_text())["ui"]["theme"] == "light"


@pytest.mark.asyncio
async def test_menu_hover_and_keyboard_help_do_not_activate_option(tmp_path):
    from textual.widgets import ListView, Static, Tooltip
    from ccswap.tui.widgets import MenuItem
    from ccswap.tui.modals import OutputModal
    fake = FakeSwitcher([make_account(1, active=True)], tmp_path)
    app = make_app(fake)
    app.TOOLTIP_DELAY = 0.01
    async with app.run_test(size=(110, 40), tooltips=True) as pilot:
        await settle(pilot)
        await menu_select(pilot, "settings-menu")
        menu = app.screen.query_one("#menu", ListView)
        item = next(i for i in menu.query(MenuItem) if i.action_id == "setting:threshold")
        menu.index = list(menu.children).index(item)
        assert all(i.tooltip for i in menu.query(MenuItem))
        before = app.threshold_pct
        await pilot.hover(item.query_one(Static))
        await pilot.pause(0.1)
        assert "utilization threshold" in str(app.screen.query_one(Tooltip).render())
        await pilot.press("question_mark")
        await pilot.pause()
        assert isinstance(app.screen, OutputModal)
        assert "utilization threshold" in app.screen._output
        assert app.threshold_pct == before
        await pilot.press("escape")
        await pilot.pause()
        assert menu.highlighted_child is item
        assert not (tmp_path / "settings.json").exists()


@pytest.mark.parametrize("sentinel", [None, USAGE_TOKEN_EXPIRED])
def test_expiring_resets_stay_visible_in_both_themes_and_narrow_rows(sentinel):
    from rich.console import Console
    from ccswap.tui.theme import CSWAP_LIGHT, Palette
    now = 1_700_000_000.0
    expiry = datetime.fromtimestamp(now + 1800, timezone.utc).isoformat()
    entry = UsageEntry(last_good={"reset_credits": {"available": 1, "expires_at": expiry}},
                       fetched_at=now, sentinel=sentinel)
    acc = make_account(1, entry=entry)
    local = datetime.fromtimestamp(now + 1800).astimezone().strftime("%Y-%m-%d %H:%M %Z (%z)")
    for palette in (Palette.DARK, Palette.from_theme(CSWAP_LIGHT)):
        for text in (card(acc, 60, now=now, palette=palette),
                     mini(acc, now, palette=palette)):
            assert text.plain.count("earliest expires in 30m") == 1
            assert local in text.plain
            assert bool("last known" in text.plain) == bool(sentinel)
            console = Console(width=40, record=True, force_terminal=False)
            console.print(text)
            rendered = console.export_text()
            assert "…" not in rendered
            assert "30m" in rendered
            assert any(span.style == f"bold {palette.sev_crit}" for span in text.spans)


@pytest.mark.asyncio
async def test_two_expiring_minis_keep_local_times_in_narrow_panel(tmp_path):
    from ccswap.tui.widgets import AccountsPanel
    now = time.time()
    expiry = datetime.fromtimestamp(now + 1800, timezone.utc)
    entry = UsageEntry(last_good={"reset_credits": {
        "available": 1, "expires_at": expiry.isoformat()}}, fetched_at=now)
    fake = FakeSwitcher([], tmp_path)
    codex = FakeSwitcher([make_account(1, entry=entry), make_account(2, entry=entry)], tmp_path)
    app = make_app(fake, codex=codex)
    async with app.run_test(size=(40, 32)) as pilot:
        await settle(pilot)
        from textual.geometry import Region
        assert "\n○ 2" in app.screen.query_one(AccountsPanel).render_text().plain
        widget = app.screen.query_one("#panel-codex")
        strips = widget.render_lines(Region(0, 0, widget.outer_size.width, widget.outer_size.height))
        # The panel's side borders are drawn on every row; read the text inside.
        visible = "".join("".join(strip.text.strip("│ ") + " " for strip in strips).split())
        clock = "".join(expiry.astimezone().strftime("%Y-%m-%d %H:%M %Z (%z)").split())
        assert visible.count(clock) == 2
        assert "usageunknown" not in visible


@pytest.mark.asyncio
@pytest.mark.parametrize('key,confirmed', [('n', False), ('y', True)])
async def test_confirmation_translates_once_and_keeps_yes_no_keys(tmp_path, key, confirmed):
    from textual.widgets import Button
    fake = FakeSwitcher([make_account(1, active=True)], tmp_path)
    app = make_app(fake)
    app.gettext = lambda text: {'Remove': 'Entfernen', 'Entfernen': 'wrong second translation'}.get(text, text)
    async with app.run_test() as pilot:
        await settle(pilot)
        app.confirm_remove('claude', make_account(1, email='fake@example.com'))
        await pilot.pause()
        assert str(app.screen.query_one('#yes', Button).label) == 'Entfernen'
        await pilot.press(key)
        await settle(pilot)
        assert any(call[0] == 'remove' for call in fake.calls) is confirmed


def test_threshold_lookup_uses_window_ids_and_spend_keeps_its_countdown():
    # The tick asks for main's window ids ("Weekly", not the "wk" shown).
    now = 1_700_000_000.0
    seen = []
    entry = UsageEntry(last_good={
        'weekly': {'pct': 42.0},
        'spend': {'pct': 30.0, 'used': 3.0, 'limit': 10.0, 'resets_at': datetime.fromtimestamp(now + 3600, timezone.utc).isoformat()},
    }, fetched_at=now)

    def threshold(window):
        seen.append(window)
        return None

    full = card(make_account(1, entry=entry), 100, now=now, threshold_for=threshold).plain
    assert 'Weekly' in seen and 'wk' not in seen
    assert 'resets 1h' in full


def test_root_menu_hides_entries_no_provider_supports(monkeypatch):
    from types import SimpleNamespace

    from ccswap import providers as registry
    from ccswap.tui.dashboard import DashboardScreen

    fake_self = SimpleNamespace(app=SimpleNamespace(gettext=lambda text: text))
    full = [action for _, action in DashboardScreen._root_entries(fake_self)]
    assert {"switch", "auto", "disable-menu"} <= set(full)

    usage_only = registry.ProviderSpec(
        "fourth", "Fourth AI", registry.Capabilities(switch=False), lambda debug=False: None
    )
    monkeypatch.setattr(registry, "PROVIDERS", {"fourth": usage_only})
    only = [action for _, action in DashboardScreen._root_entries(fake_self)]
    assert "switch" not in only and "auto" not in only and "disable-menu" not in only
    assert "watch" in only and "add-menu" in only and "remove-menu" in only


def test_view_help_names_all_four_views():
    from ccswap.tui.overview import tabs
    from ccswap.tui.option_help import option_help

    text = option_help("setting:view")
    assert len(tabs()) == 6
    assert all(word in text for word in ("all providers", "Claude Code", "Codex", "Antigravity", "OpenCode", "Grok"))


def test_top_level_help_lists_agy():
    import subprocess

    out = subprocess.run(
        [sys.executable, "-m", "ccswap", "--help"], capture_output=True, text=True, check=True
    ).stdout
    assert "agy <command>" in out


def test_auto_view_candidates_drop_windows_past_their_reset():
    from ccswap.tui.autoview import current_windows

    past, future = "2020-01-01T00:00:00+00:00", "2999-01-01T00:00:00+00:00"
    last_good = {
        "five_hour": {"utilization": 90.0, "resets_at": past},
        "seven_day": {"utilization": 20.0, "resets_at": future},
        "scoped": [
            {"name": "Fable", "pct": 100.0, "resets_at": past},
            {"name": "Opus", "pct": 10.0, "resets_at": future},
        ],
    }
    out = current_windows(last_good)
    assert "five_hour" not in out and "seven_day" in out
    assert [w["name"] for w in out["scoped"]] == ["Opus"]
    assert current_windows(None) is None


@pytest.mark.asyncio
class TestQuitDuringRefresh:
    """Quitting abandons a usage refresh in flight unless it is renewing a login."""

    async def test_refresh_runs_on_a_daemon_thread(self, tmp_path):
        # Not the loop's default executor, which asyncio.run joins at exit:
        # a slow fetch there held the quit for its whole network timeout.
        seen = []

        class Recording(FakeSwitcher):
            def accounts_snapshot(self, fetch=None):
                seen.append(threading.current_thread().daemon)
                return super().accounts_snapshot(fetch)

        app = make_app(Recording([make_account(1, active=True)], tmp_path), manual_poll=True)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot, group="refresh-normal:claude")
        assert seen and all(seen)

    async def test_quit_abandons_a_refresh_in_flight(self, tmp_path):
        acc = make_account(1, active=True)
        fake = BlockingSnapshotSwitcher(acc, acc, tmp_path)
        app = make_app(fake, manual_poll=True)
        async with app.run_test(size=(100, 32)) as pilot:
            await wait_event(fake.normal_started)
            await pilot.press("q")
        assert app.finish_exit(grace_s=0, timeout_s=0)
        assert not fake.normal_done.is_set()
        fake.normal_release.set()

    async def test_quit_waits_for_a_login_renewal(self, tmp_path):
        from ccswap import exit_guard

        acc = make_account(1, active=True)

        class Renewing(BlockingSnapshotSwitcher):
            def accounts_snapshot(self, fetch=None):
                if fetch is None:
                    exit_guard.pin()  # what a token POST does
                return super().accounts_snapshot(fetch)

        fake = Renewing(acc, acc, tmp_path)
        app = make_app(fake, manual_poll=True)
        async with app.run_test(size=(100, 32)) as pilot:
            await wait_event(fake.normal_started)
            await pilot.press("q")
        notices = []
        assert not app.finish_exit(lambda: notices.append(1), grace_s=0.05, timeout_s=0.05)
        assert notices == [1]
        fake.normal_release.set()
        assert await asyncio.to_thread(app.finish_exit, grace_s=5)
        assert fake.normal_done.is_set()
