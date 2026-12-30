"""The Freehand dashboard works with no Codex accounts, executable, or quota source."""

import json
import os
import time

import pytest

from ccswap import freehand, providers
from ccswap.tui import commands, overview
from ccswap.tui.modals import ConfirmModal
from ccswap.tui.widgets import AccountItem
from tests.test_freehand import Store
from tests.test_tui import FakeSwitcher, make_app, settle


@pytest.fixture
def native(tmp_path, monkeypatch, provider_factory):
    store = Store()
    store.root = tmp_path / "profile"
    monkeypatch.setattr(freehand, "_store", lambda: store)
    monkeypatch.setattr(providers, "_has_freehand", lambda: True)
    monkeypatch.setattr("ccswap.claude_integration.mod_installed", lambda: False)
    provider_factory("opencode-ultra", lambda: FakeSwitcher([], tmp_path))
    return store


def metadata(store, name, data):
    path = store.root / "sessions" / name / ".state" / "meta.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_optional_dashboard_not_a_generic_provider(native, monkeypatch):
    assert "freehand" not in providers.PROVIDERS
    assert "freehand" in overview.tabs()
    monkeypatch.setattr(providers, "_has_freehand", lambda: False)
    assert "freehand" not in overview.tabs()


def test_local_activity_is_not_a_plan_balance_or_an_account_total(native):
    metadata(native, "recent", {"model_calls": 8, "input_tokens": 5120, "output_tokens": 81})
    old = metadata(native, "old", {"model_calls": 20})
    os.utime(old, (time.time() - 8 * 86400,) * 2)
    metadata(native, "unavailable", {}).write_text("{")
    metadata(native, "invalid", {"model_calls": "not a count"})
    adapter = freehand.FreehandAccounts()
    snap = adapter.accounts_snapshot()
    assert snap.activity == freehand.LocalActivity(8, 5120, 81)
    assert all(row.usage.last_good is None for row in snap.accounts)
    assert "not-a-credential" not in repr(snap) and "not-for-display" not in repr(snap)
    native.data["active"] = "two"
    assert adapter.accounts_snapshot().active_number == "2"  # account changes don't wait for the activity cache


def test_reject_slot_reuse_while_dialog_is_open(native):
    adapter = freehand.FreehandAccounts()
    shown = adapter.accounts_snapshot()
    records = native.data["accounts"]
    records["new"] = dict(records.pop("two"), subject="new")
    with pytest.raises(freehand.FreehandError, match="changed"):
        adapter.switch_to("2", shown=shown)
    assert native.writes == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [(142, 39), (80, 24)])
async def test_freehand_only_dashboard_switch_and_watch(native, tmp_path, size):
    metadata(native, "recent", {"model_calls": 8, "input_tokens": 5120, "output_tokens": 81})
    app = make_app(FakeSwitcher([], tmp_path))
    async with app.run_test(size=size) as pilot:
        await settle(pilot)
        panel = app.screen.query_one("#panel-freehand")
        assert panel.display and "Freehand" in app.screen.query_one(overview.HeaderBar).render().plain
        text = panel.render().plain
        assert "one@example.org" in text and "two@example.org" in text and "ACTIVE" in text
        assert "chatgpt.com/settings/usage" in text and "8 calls" in text and "5.1k in" in text
        assert "%" not in text and "Codex" not in text
        assert not any("remove:freehand" in item[1] for item in app.screen._remove_entries())
        assert not any("Remove Freehand" in c.label for c in commands.account_commands(app))
        await pilot.press("left")
        await settle(pilot)
        assert app._view == "freehand"
        app.apply_mask(True)
        await settle(pilot)
        assert "two@example.org" not in panel.render().plain
        await pilot.press("s")
        await settle(pilot)
        assert [a.provider for a in app.screen.query(AccountItem)] == ["freehand", "freehand"]
        await pilot.press("down", "enter")
        await settle(pilot)
        assert isinstance(app.screen, ConfirmModal)
        assert "conversation history" in app.screen._message and "two@example.org" not in app.screen._message
        await pilot.press("escape")
        await settle(pilot)
        assert native.writes == 0
        await pilot.press("w")
        await settle(pilot)
        assert not commands.account_commands(app)  # watch starts read-only
        await pilot.press("s", "down", "enter")
        await settle(pilot)
        assert isinstance(app.screen, ConfirmModal)
        await pilot.press("y")
        await settle(pilot)
        assert native.data["active"] == "two" and native.writes == 1
        assert app.snapshots["freehand"].active_number == "2"


@pytest.mark.asyncio
async def test_disabled_and_signed_out_registrations_are_not_targets(native, tmp_path):
    native.data["accounts"]["two"].pop("refresh_token")
    app = make_app(FakeSwitcher([], tmp_path))
    async with app.run_test() as pilot:
        await settle(pilot)
        assert "signed out" in app.screen.query_one("#panel-freehand").render().plain
        assert not any("Switch Freehand" in c.label for c in commands.account_commands(app))
        app.do_switch("freehand", "2")
        await settle(pilot)
        assert not isinstance(app.screen, ConfirmModal)
        assert native.writes == 0
