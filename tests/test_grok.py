"""Tests for the Grok CLI provider (ccswap grok)."""

from __future__ import annotations

import base64
import json
import os
import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from ccswap import cli, grok, keeper, paths, providers
from ccswap.grok import (
    SWITCH_NOTE,
    GrokAccountSwitcher,
    GrokCredential,
    GrokError,
    get_grok_home,
)
from ccswap.json_output import SCHEMA_VERSION, USAGE_API_KEY
from ccswap.locking import FileLock
from ccswap.models import AccountsSnapshot


def _jwt(claims: dict) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"RS256","typ":"JWT"}').rstrip(b"=").decode()
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    return f"{header}.{body}.sig"


def _auth_doc(
    email: str = "alice@example.com",
    *,
    user_id: str = "user-1",
    team_id: str = "team-1",
    team_name: str = "personal",
    auth_mode: str = "oidc",
    refresh_token: str | None = "rt-1",
    key: str | None = None,
    issuer_key: str = "https://auth.x.ai::client-1",
    expires_at: str = "2027-01-01T15:59:36Z",
) -> dict:
    token = key or _jwt({"sub": user_id, "email": email, "team_id": team_id, "exp": 1798819176})
    entry: dict = {
        "key": token,
        "auth_mode": auth_mode,
        "user_id": user_id,
        "email": email,
        "team_id": team_id,
        "coding_data_team": team_name,
        "expires_at": expires_at,
    }
    if refresh_token is not None:
        entry["refresh_token"] = refresh_token
    return {issuer_key: entry}


def _write_auth(grok_home: Path, doc: dict) -> Path:
    grok_home.mkdir(parents=True, exist_ok=True)
    path = grok_home / "auth.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


@pytest.fixture
def env(tmp_path):
    backup_dir = tmp_path / "backup" / "grok"
    grok_home = tmp_path / "grok-home"
    switcher = GrokAccountSwitcher(backup_dir=backup_dir, grok_home=grok_home)
    return switcher, grok_home, backup_dir


# ---- credential parsing ----------------------------------------------------


def test_parse_standard_oidc_auth():
    doc = _auth_doc("Alice@Example.com", user_id="u1", team_id="t1", team_name="personal")
    cred = GrokCredential.parse(doc)
    assert cred.email == "alice@example.com"
    assert cred.user_id == "u1"
    assert cred.team_id == "t1"
    assert cred.team_name == "personal"
    assert cred.auth_mode == "oidc"
    assert cred.kind == "oauth"
    assert cred.expires_at is not None
    assert cred.access_token_fp is not None


def test_parse_falls_back_to_jwt_claims_and_api_key_mode():
    token = _jwt({"sub": "sub-99", "email": "jwt@example.com", "team_id": "t-jwt", "exp": 1900000000})
    cred = GrokCredential.parse({"https://api.x.ai": {"key": token}})
    assert cred.email == "jwt@example.com"
    assert cred.user_id == "sub-99"
    assert cred.team_id == "t-jwt"
    assert cred.auth_mode == "api_key"
    assert cred.kind == "api_key"
    assert cred.expires_at == 1900000000.0


def test_parse_rejects_empty_or_invalid_auth():
    with pytest.raises(GrokError):
        GrokCredential.parse({})
    with pytest.raises(GrokError):
        GrokCredential.parse({"https://auth.x.ai": {"email": "a@b.com"}})
    with pytest.raises(GrokError):
        GrokCredential.parse({"https://auth.x.ai": {"key": "tok", "email": "bad\nemail@x.com"}})


def test_get_grok_home_respects_env(monkeypatch, tmp_path):
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "custom-grok"))
    assert get_grok_home() == tmp_path / "custom-grok"


# ---- add / list / status / switch / remove ---------------------------------


def test_add_list_status_roundtrip(env, capsys):
    switcher, grok_home, _ = env
    assert switcher.accounts_snapshot().accounts == ()
    assert not switcher.sequence_file.exists()

    _write_auth(grok_home, _auth_doc("alice@example.com", user_id="u1", team_id="t1"))
    switcher.add_account()
    assert "Saved Grok account 1: alice@example.com" in capsys.readouterr().out

    # Re-adding the same account refreshes slot 1 in place without creating slot 2.
    _write_auth(
        grok_home,
        _auth_doc("alice@example.com", user_id="u1", team_id="t1", refresh_token="rt-2"),
    )
    switcher.add_account()
    assert "Saved Grok account 1: alice@example.com" in capsys.readouterr().out

    payload = switcher.list_payload()
    assert payload["schemaVersion"] == SCHEMA_VERSION
    assert payload["provider"] == "grok"
    assert payload["activeAccountNumber"] == 1
    assert len(payload["accounts"]) == 1
    row = payload["accounts"][0]
    assert row["number"] == 1
    assert row["email"] == "alice@example.com"
    assert row["active"] is True
    assert row["authMode"] == "oidc"
    assert row["usage"] is None

    status = switcher.status(json_output=True)
    assert status == {"provider": "grok", "activeAccountNumber": 1, "email": "alice@example.com"}
    assert json.loads(capsys.readouterr().out) == status


def test_add_without_login_fails(env):
    switcher, _, _ = env
    with pytest.raises(GrokError, match="grok login"):
        switcher.add_account()


def test_switch_preserves_refreshed_and_unsaved_logins(env, capsys):
    switcher, grok_home, _ = env
    doc1 = _auth_doc("alice@example.com", user_id="u1", team_id="t1", refresh_token="rt-1")
    doc2 = _auth_doc("bob@example.com", user_id="u2", team_id="t2", refresh_token="rt-2")

    _write_auth(grok_home, doc1)
    switcher.add_account()
    _write_auth(grok_home, doc2)
    switcher.add_account()
    capsys.readouterr()

    # Simulate Grok refreshing bob's token on disk before switching back to alice.
    doc2_refreshed = _auth_doc("bob@example.com", user_id="u2", team_id="t2", refresh_token="rt-2-new")
    _write_auth(grok_home, doc2_refreshed)

    result = switcher.switch_to("1", json_output=True)
    assert result["provider"] == "grok"
    assert result["switched"] is True
    assert result["from"] == {"number": 2, "email": "bob@example.com"}
    assert result["to"] == {"number": 1, "email": "alice@example.com"}
    assert result["note"] == SWITCH_NOTE
    assert json.loads((grok_home / "auth.json").read_text(encoding="utf-8")) == doc1

    # Bob's refreshed token was saved before overwriting auth.json.
    saved_bob = json.loads((switcher.backup_dir / "credentials-2.json").read_text(encoding="utf-8"))
    assert saved_bob == doc2_refreshed

    # Switching while an unsaved third login is active captures it as slot 3 first.
    doc3 = _auth_doc("carol@example.com", user_id="u3", team_id="t3", refresh_token="rt-3")
    _write_auth(grok_home, doc3)
    res2 = switcher.switch_to("bob@example.com")
    assert res2["to"] == {"number": 2, "email": "bob@example.com"}
    assert json.loads((grok_home / "auth.json").read_text(encoding="utf-8")) == doc2_refreshed
    listed = switcher.list_payload()
    assert [a["email"] for a in listed["accounts"]] == [
        "alice@example.com",
        "bob@example.com",
        "carol@example.com",
    ]
    assert listed["activeAccountNumber"] == 2


def test_same_email_different_teams_get_distinct_slots_and_require_slot_number(env):
    switcher, grok_home, _ = env
    _write_auth(grok_home, _auth_doc("alice@example.com", user_id="u1", team_id="t-personal", team_name="personal"))
    switcher.add_account()
    _write_auth(grok_home, _auth_doc("alice@example.com", user_id="u1", team_id="t-acme", team_name="acme"))
    switcher.add_account()

    listed = switcher.list_payload()
    assert len(listed["accounts"]) == 2
    assert listed["accounts"][1]["teamName"] == "acme"

    with pytest.raises(GrokError, match="Multiple Grok accounts"):
        switcher.switch_to("alice@example.com")

    res = switcher.switch_to("1")
    assert res["to"]["number"] == 1


def test_remove_account_and_shown_guard(env, capsys):
    switcher, grok_home, _ = env
    _write_auth(grok_home, _auth_doc("alice@example.com", user_id="u1", team_id="t1"))
    switcher.add_account()
    snap = switcher.accounts_snapshot()
    row = snap.accounts[0].row

    # Stale shown identity is refused without deleting.
    wrong = {**row, "email": "someone-else@example.com"}
    with pytest.raises(Exception, match="another account"):
        switcher.remove_account("1", assume_yes=True, shown=wrong)
    assert len(switcher.list_payload()["accounts"]) == 1

    # Matching shown identity succeeds.
    switcher.remove_account("1", assume_yes=True, shown=row)
    assert switcher.list_payload()["accounts"] == []
    assert not (switcher.backup_dir / "credentials-1.json").exists()


def test_api_key_login_sets_api_key_sentinel(env):
    switcher, grok_home, _ = env
    doc = _auth_doc("api@example.com", auth_mode="api_key", refresh_token=None, key="xai-key-123")
    _write_auth(grok_home, doc)
    switcher.add_account()
    snap = switcher.accounts_snapshot()
    assert isinstance(snap, AccountsSnapshot)
    assert snap.accounts[0].kind == "api_key"
    assert snap.accounts[0].usage.sentinel == USAGE_API_KEY


def test_symlinked_or_corrupt_auth_refused_and_degrades_list(env):
    switcher, grok_home, tmp_backup = env
    _write_auth(grok_home, _auth_doc("alice@example.com", user_id="u1", team_id="t1"))
    switcher.add_account()

    # Corrupt auth.json: list degrades to saved accounts with error; switch refuses.
    (grok_home / "auth.json").write_text("{not json", encoding="utf-8")
    payload = switcher.list_payload()
    assert len(payload["accounts"]) == 1
    assert payload["activeAccountNumber"] is None
    assert payload["error"]
    with pytest.raises(GrokError):
        switcher.switch_to("1")

    # Symlinked auth.json is also refused (skip if platform/privileges disallow symlinks).
    target = tmp_backup.parent / "elsewhere.json"
    target.write_text(json.dumps(_auth_doc("alice@example.com")), encoding="utf-8")
    (grok_home / "auth.json").unlink()
    try:
        os.symlink(target, grok_home / "auth.json")
    except OSError:
        pytest.skip("symlinks not supported in this environment")
    with pytest.raises(GrokError, match="symlink"):
        switcher.add_account()


def test_snapshot_stamp_changes_when_auth_changes(env):
    switcher, grok_home, _ = env
    _write_auth(grok_home, _auth_doc("alice@example.com", user_id="u1", team_id="t1"))
    switcher.add_account()
    stamp1 = switcher.snapshot_stamp()
    _write_auth(grok_home, _auth_doc("bob@example.com", user_id="u2", team_id="t2", refresh_token="rt-longer"))
    stamp2 = switcher.snapshot_stamp()
    assert stamp1 != stamp2


# ---- borrowed logins, Grok's own lock, late team IDs ------------------------


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _refresh_tokens(path: Path) -> list:
    return [entry.get("refresh_token") for entry in _read(path).values()]


def test_borrowed_login_keeps_the_saved_refresh_token(env, monkeypatch, capsys):
    switcher, grok_home, backup_dir = env
    monkeypatch.setattr(paths, "get_backup_root", lambda: backup_dir.parent)
    monkeypatch.setenv("GROK_HOME", str(grok_home))
    alice = _auth_doc("alice@example.com", user_id="u1", team_id="t1", refresh_token="rt-alice")
    bob = _auth_doc("bob@example.com", user_id="u2", team_id="t2", refresh_token="rt-bob")
    for doc in (alice, bob):
        _write_auth(grok_home, doc)
        switcher.add_account()
    switcher.switch_to("1")

    borrowed = _auth_doc("alice@example.com", user_id="u1", team_id="t1", refresh_token=None, key="borrowed")
    assert keeper._install("grok", borrowed, None, True) is True
    capsys.readouterr()
    switcher.add_account()
    assert "Kept the saved Grok login with its refresh token" in capsys.readouterr().out
    assert _read(backup_dir / "credentials-1.json") == alice

    switcher.switch_to("2")
    switcher.switch_to("1")
    assert _read(backup_dir / "credentials-1.json") == alice
    assert _read(grok_home / "auth.json") == alice


def test_borrowed_login_is_saved_when_the_slot_has_no_refresh_token(env):
    switcher, grok_home, backup_dir = env
    _write_auth(grok_home, _auth_doc(user_id="u1", refresh_token=None, key="old"))
    switcher.add_account()
    newer = _auth_doc(user_id="u1", refresh_token=None, key="new")
    _write_auth(grok_home, newer)
    switcher.add_account()
    assert _read(backup_dir / "credentials-1.json") == newer


def test_switch_shares_the_keeper_lock(env):
    switcher, _, backup_dir = env
    assert switcher._lock().lock_path == backup_dir.parent / ".lock"


def test_switch_waits_for_a_grok_renewal_and_saves_the_new_token(env):
    switcher, grok_home, backup_dir = env
    for name, uid in (("alice", "u1"), ("bob", "u2")):
        _write_auth(grok_home, _auth_doc(f"{name}@example.com", user_id=uid, refresh_token=f"rt-{name}"))
        switcher.add_account()

    renewing = FileLock(grok_home / "auth.json.lock")
    assert renewing.acquire()
    switching = threading.Thread(target=switcher.switch_to, args=("1",))
    try:
        switching.start()
        time.sleep(0.3)
        _write_auth(grok_home, _auth_doc("bob@example.com", user_id="u2", refresh_token="rt-bob-new"))
    finally:
        renewing.release()
    switching.join(timeout=10)
    assert not switching.is_alive()
    assert _refresh_tokens(backup_dir / "credentials-2.json") == ["rt-bob-new"]
    assert _refresh_tokens(grok_home / "auth.json") == ["rt-alice"]
    assert (grok_home / "auth.json.lock").exists()


@pytest.mark.parametrize("action", ["add", "switch"])
def test_busy_grok_lock_changes_nothing(env, monkeypatch, action):
    switcher, grok_home, backup_dir = env
    for name, uid in (("alice", "u1"), ("bob", "u2")):
        _write_auth(grok_home, _auth_doc(f"{name}@example.com", user_id=uid))
        switcher.add_account()
    files = [grok_home / "auth.json", *backup_dir.glob("*.json")]
    before = [path.read_bytes() for path in files]
    monkeypatch.setattr(grok, "_RENEWAL_LOCK_TIMEOUT_S", 0.0, raising=False)
    with FileLock(grok_home / "auth.json.lock"):
        with pytest.raises(GrokError, match="Grok is renewing its login, try again"):
            switcher.add_account() if action == "add" else switcher.switch_to("1")
    assert [path.read_bytes() for path in files] == before


def test_late_team_id_updates_the_same_slot(env):
    switcher, grok_home, backup_dir = env
    _write_auth(grok_home, _auth_doc("bob@example.com", user_id="u2", team_id="t2"))
    switcher.add_account()
    _write_auth(grok_home, _auth_doc(user_id="u1", team_id="", key="device-login"))
    switcher.add_account()
    filled_in = _auth_doc(user_id="u1", team_id="t1", key="device-login", refresh_token="rt-next")
    _write_auth(grok_home, filled_in)
    assert switcher.list_payload()["activeAccountNumber"] == 2

    switcher.switch_to("1")
    rows = switcher.list_payload()["accounts"]
    assert [(row["number"], row.get("teamId")) for row in rows] == [(1, "t2"), (2, "t1")]
    assert _read(backup_dir / "credentials-2.json") == filled_in


def test_exact_team_wins_over_a_slot_without_one(env):
    switcher, grok_home, _ = env
    _write_auth(grok_home, _auth_doc(user_id="u1", team_id="t1", key="k"))
    switcher.add_account()
    data = switcher._roster()
    data["accounts"] = {
        "1": {**data["accounts"]["1"], "teamId": ""},
        "2": {**data["accounts"]["1"], "teamId": "t1"},
    }
    login = GrokCredential.parse(_auth_doc(user_id="u1", team_id="t1", key="k"))
    assert switcher._matching(data, login) == "2"


def test_api_key_only_login_can_be_added_and_switched(env, capsys):
    switcher, grok_home, _ = env
    oauth = _auth_doc("alice@example.com", user_id="u1", team_id="t1")
    _write_auth(grok_home, oauth)
    switcher.add_account()
    stored = {"xai::api_key": {"key": "xai-secret-one", "auth_mode": "api_key", "user_id": ""}}
    _write_auth(grok_home, stored)

    # An unsaved API key does not block a switch, and is not lost by it.
    switcher.switch_to("1")
    assert _read(grok_home / "auth.json") == oauth
    switcher.switch_to("2")
    assert _read(grok_home / "auth.json") == stored

    other = {"xai::api_key": {"key": "xai-secret-two", "auth_mode": "api_key", "user_id": ""}}
    _write_auth(grok_home, other)
    switcher.add_account()
    switcher.add_account()
    rows = switcher.list_accounts()["accounts"]
    assert [row["authMode"] for row in rows] == ["oidc", "api_key", "api_key"]
    assert rows[1]["email"].startswith("api-key-") and rows[1]["email"].endswith("@grok.local")
    assert rows[1]["email"] != rows[2]["email"]
    assert "xai-secret" not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("fields", "shown"),
    [
        ({"team_name": "Team One"}, "Team One"),
        ({"team_name": "Team One", "coding_data_team": "other"}, "Team One"),
        ({"team_name": " ", "coding_data_team": "acme"}, "acme"),
        ({"coding_data_team": "personal"}, "Grok"),
    ],
)
def test_team_name_is_shown(env, capsys, fields, shown):
    switcher, grok_home, _ = env
    doc = _auth_doc()
    entry = next(iter(doc.values()))
    del entry["coding_data_team"]
    entry.update(fields)
    _write_auth(grok_home, doc)
    switcher.add_account()
    switcher.list_accounts()
    assert f"[{shown}]" in capsys.readouterr().out


# ---- CLI and provider registry integration ---------------------------------


def test_cli_grok_verbs_route_through_generic_parser(tmp_path, monkeypatch, capsys):
    grok_home = tmp_path / "grok-home"
    backup_dir = tmp_path / "backup" / "grok"
    _write_auth(grok_home, _auth_doc("alice@example.com", user_id="u1", team_id="t1"))

    def make_switcher(debug: bool = False):
        return GrokAccountSwitcher(backup_dir=backup_dir, grok_home=grok_home, debug=debug)

    spec = providers.get("grok")
    assert spec.cli is None
    monkeypatch.setitem(providers.PROVIDERS, "grok", type(spec)(
        spec.id, spec.label, spec.capabilities, make_switcher, spec.cli
    ))

    def run(*argv):
        with patch.object(sys, "argv", ["ccswap", *argv]), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch("ccswap.update_check.check_for_update", return_value=None):
            cli.main()

    run("grok", "add")
    assert "Saved Grok account 1: alice@example.com" in capsys.readouterr().out

    run("grok", "list", "--json")
    listed = json.loads(capsys.readouterr().out)
    assert listed["provider"] == "grok"
    assert listed["activeAccountNumber"] == 1

    run("grok", "status", "--json")
    st = json.loads(capsys.readouterr().out)
    assert st == {"provider": "grok", "activeAccountNumber": 1, "email": "alice@example.com"}

    _write_auth(grok_home, _auth_doc("bob@example.com", user_id="u2", team_id="t2"))
    run("grok", "add")
    capsys.readouterr()

    run("grok", "switch", "1", "--json")
    sw = json.loads(capsys.readouterr().out)
    assert sw["switched"] is True and sw["to"]["number"] == 1

    run("grok", "remove", "2", "--yes")
    assert "Removed saved Grok account 2" in capsys.readouterr().out

    # Grok has no usage command yet.
    with pytest.raises(SystemExit) as raised:
        run("grok", "usage")
    assert raised.value.code == 2


@pytest.mark.asyncio
async def test_grok_renders_in_tui_dashboard(tmp_path, provider_factory):
    from textual.geometry import Region
    from tests.test_tui import FakeSwitcher, make_app, settle

    grok_home = tmp_path / "grok-home"
    backup_dir = tmp_path / "backup" / "grok"
    _write_auth(grok_home, _auth_doc("grokuser@example.com", user_id="u1", team_id="t1"))
    switcher = GrokAccountSwitcher(backup_dir=backup_dir, grok_home=grok_home)
    switcher.add_account()

    provider_factory("grok", lambda debug=False: switcher)
    app = make_app(FakeSwitcher([], tmp_path))
    async with app.run_test(size=(132, 40)) as pilot:
        await settle(pilot)
        panel = app.screen.query_one("#panel-grok")
        strips = panel.render_lines(Region(0, 0, panel.outer_size.width, panel.outer_size.height))
        rendered = "\n".join(strip.text for strip in strips)
        assert "grokuser@example.com" in rendered

