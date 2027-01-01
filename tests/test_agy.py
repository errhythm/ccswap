"""Synthetic custody and CLI tests, with no real Antigravity process or store.

Failure cases include encoded Keychain values, malformed roster/auth/cache, unsafe slots and backends,
write denial/timeout/uncertainty, external writers, lost refreshed credentials,
malformed quota groups, expired access tokens, secret diagnostics, combined JSON,
and a dashboard selecting the wrong provider or inventing a weekly pace for 5h.
"""

from __future__ import annotations

import base64
import concurrent.futures
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from ccswap.exceptions import ClaudeSwitchError
from ccswap import agy, cli, macos_keychain, providers

# Looked up before the provider fixture replaces shutil.which with a fake.
_REAL_AGY = shutil.which("agy")


def auth(email="one@example.com", **extra):
    return {
        "auth_method": "consumer", "id_token_email": email,
        "token": {"access_token": "synthetic-access", "refresh_token": "synthetic-refresh",
                  "expiry": "2000-01-01T00:00:00Z"},
        "writer_id": "synthetic-writer", "future_field": {"preserve": True}, **extra,
    }


def quota():
    return {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [
        {"name": name, "description": "Synthetic quota", "buckets": [
            {"id": f"{name}-{window}", "name": f"{window} limit remaining", "window": window,
             "remaining_fraction": 0.75, "reset_time": "2030-01-01T00:00:00Z"}
            for window in windows]}
        for name, windows in (("Gemini Models", ("weekly", "5h")),
                              ("Claude and GPT models", ("weekly", "5h")),
                              ("Gemini 4 Argon", ("weekly",)))
    ]}}}


@pytest.fixture
def provider(monkeypatch, block_real_keychain):
    for key in (*agy._SSH_KEYS, "ANTIGRAVITY_GEMINI_DIR"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(agy, "sys", SimpleNamespace(platform="darwin"))
    fake_binary = str((Path.home() / "synthetic-agy").absolute())
    monkeypatch.setattr(agy.shutil, "which", lambda name: fake_binary)

    def usage(argv, **kwargs):
        assert argv == [fake_binary, "usage", "--json"]
        return SimpleNamespace(returncode=0, stdout=json.dumps(quota()), stderr="")

    monkeypatch.setattr(agy.spawn, "run", usage)
    return agy.AgyAccountSwitcher()


def native(document):
    macos_keychain.set_password("gemini", "antigravity", json.dumps(document))


def read_native():
    return json.loads(macos_keychain.get_password("gemini", "antigravity"))


def two_accounts(provider):
    native(auth())
    provider.add_account()
    native(auth("two@example.com"))
    provider.add_account()


def test_capture_switch_preserves_full_wrappers_and_unknown_outgoing(provider, monkeypatch):
    import logging

    monkeypatch.setattr(logging.getLogger("ccswap"), "handlers", [])
    two_accounts(provider)
    outgoing = auth("unknown@example.com", future_field={"revision": 3})
    native(outgoing)
    result = provider.switch_to("1", json_output=True)
    assert result["to"] == {"number": 1, "email": "one@example.com"}
    assert read_native() == auth()
    assert json.loads(provider._credential_path("3").read_text()) == outgoing
    assert provider.status()["activeAccountNumber"] == 1
    for handler in logging.getLogger("ccswap").handlers:
        handler.close()
    log = (provider.backup_dir.parent / "claude-swap.log").read_text()
    assert log.rstrip().endswith("Switched agy from account 3 to 1")  # the captured login
    if os.name != "nt":
        assert provider.backup_dir.stat().st_mode & 0o777 == 0o700
        for path in provider.backup_dir.iterdir():
            assert path.stat().st_mode & 0o777 == 0o600


def test_add_decodes_go_keyring_value_without_changing_native_login(provider):
    document = auth(future_field={"preserve": "non-ASCII 雪"})
    encoded = "go-keyring-base64:" + base64.b64encode(
        json.dumps(document, ensure_ascii=False).encode("utf-8")
    ).decode("ascii")
    macos_keychain.set_password("gemini", "antigravity", encoded)

    provider.add_account()

    assert json.loads(provider._credential_path("1").read_text()) == document
    assert provider.status()["activeAccountNumber"] == 1
    assert macos_keychain.get_password("gemini", "antigravity") == encoded


def test_unified_keychain_item_wins_over_stale_legacy_item(provider):
    # agy 1.5.30+: the live login moves to "antigravity-unified" and the old
    # item stays behind without id_token_email (issue #106).
    stale = {"auth_method": "consumer", "token": auth()["token"], "writer_id": "synthetic"}
    macos_keychain.set_password("gemini", "antigravity", json.dumps(stale))
    macos_keychain.set_password("gemini", "antigravity-unified", json.dumps(auth(unified=True)))
    provider.add_account()
    macos_keychain.set_password("gemini", "antigravity-unified", json.dumps(auth("two@example.com")))
    provider.add_account()

    provider.switch_to("1")

    assert json.loads(macos_keychain.get_password("gemini", "antigravity-unified")) == auth(unified=True)
    assert json.loads(macos_keychain.get_password("gemini", "antigravity")) == stale
    assert provider.status()["activeAccountNumber"] == 1


def test_switch_without_unified_item_writes_legacy_item(provider):
    two_accounts(provider)
    provider.switch_to("1")
    assert read_native() == auth()
    assert macos_keychain.get_password("gemini", "antigravity-unified") is None


@pytest.mark.parametrize("encoded", [
    "go-keyring-base64:not-base64!",
    "go-keyring-base64:/w==",
    "go-keyring-base64:" + base64.b64encode(b"synthetic-not-json").decode(),
    "go-keyring-base64:" + base64.b64encode(b"[]").decode(),
])
def test_invalid_go_keyring_value_does_not_save_or_leak(provider, encoded):
    macos_keychain.set_password("gemini", "antigravity", encoded)
    with pytest.raises(agy.AgyError) as raised:
        provider.add_account()
    assert str(raised.value) == "Invalid Antigravity native credentials"
    assert not provider.sequence_file.exists()
    assert macos_keychain.get_password("gemini", "antigravity") == encoded


def test_remove_deletes_only_backup_and_leaves_native_login(provider):
    native(auth())
    provider.add_account()
    provider.remove_account("1", assume_yes=True)
    assert not provider._credential_path("1").exists()
    assert read_native() == auth()
    assert provider.list_payload()["accounts"] == []


def test_remove_refuses_an_account_the_dialog_did_not_name(provider):
    native(auth())
    provider.add_account()
    drawn = provider.accounts_snapshot(fetch=set()).accounts[0].row
    with pytest.raises(ClaudeSwitchError, match="another account"):
        provider.remove_account("1", assume_yes=True, shown={**drawn, "email": "old@example.com"})
    assert provider._credential_path("1").exists()
    provider.remove_account("1", assume_yes=True, shown=drawn)
    assert not provider._credential_path("1").exists()


@pytest.mark.parametrize("bad", [
    {"version": 1, "accounts": {"../native": {}}},
    {"version": 1, "accounts": {"²": {}}},
    {"version": 2, "accounts": {}},
    {"version": True, "accounts": {}},
    {"version": 1, "accounts": []},
])
def test_corrupt_roster_fails_closed(provider, bad):
    provider._write(provider.sequence_file, bad)
    with pytest.raises(agy.AgyError, match="roster"):
        provider.list_payload()


@pytest.mark.parametrize("changes", [
    {"auth_method": "gcp"}, {"auth_method": "oauth-personal"},
    {"wif_provider": "synthetic-workforce"}, {"project_id": "synthetic-project"},
    {"token": {"access_token": "synthetic-only-access"}},
    {"id_token_email": "bad\x1b[2J@example.com"},
])
def test_unsupported_auth_cannot_mutate(provider, changes):
    native(auth(**changes))
    with pytest.raises(agy.AgyError):
        provider.add_account()
    assert not provider.sequence_file.exists()


def test_empty_inventory_cross_platform_never_reads_native(provider, monkeypatch):
    monkeypatch.setattr(agy.sys, "platform", "win32")
    monkeypatch.setattr(macos_keychain, "get_password", lambda *_: pytest.fail("native read"))
    assert provider.list_payload()["accounts"] == []
    assert provider.accounts_snapshot().accounts == ()
    assert provider.status()["activeAccountNumber"] is None


def test_unsupported_platform_mutation_fails(provider, monkeypatch):
    monkeypatch.setattr(agy.sys, "platform", "linux")
    with pytest.raises(agy.AgyError, match="macOS"):
        provider.add_account()


@pytest.mark.parametrize("kind", ["fallback", "marker", "override", "denied"])
def test_ambiguous_or_failed_native_backend_fails_closed(provider, monkeypatch, kind):
    two_accounts(provider)
    before = read_native()
    if kind == "fallback":
        provider._write(Path.home() / agy._RELATIVE_AUTH, auth())
    elif kind == "marker":
        marker = Path.home() / agy._RELATIVE_AUTH.parent / "cache/antigravity-keyring-unavailable"
        agy._private_dir(marker.parent)
        marker.touch()
    elif kind == "override":
        monkeypatch.setenv("ANTIGRAVITY_GEMINI_DIR", "/synthetic/root")
    else:
        def denied(*_):
            raise macos_keychain.KeychainError("synthetic-refresh secret must stay private")
        monkeypatch.setattr(macos_keychain, "get_password", denied)
    with pytest.raises(agy.AgyError) as raised:
        provider.switch_to("1")
    assert "synthetic-refresh" not in str(raised.value)
    if kind != "denied":
        assert read_native() == before


@pytest.mark.parametrize("json_output", [True, False])
def test_list_shows_cached_accounts_when_native_backend_conflicts(provider, monkeypatch, capsys, json_output):
    """#56: a Keychain/fallback-file conflict blocks switching, not the listing."""
    two_accounts(provider)
    provider.list_payload()  # caches usage for both accounts
    fallback = Path.home() / agy._RELATIVE_AUTH
    provider._write(fallback, auth("stale@example.com"))
    before = (read_native(), fallback.read_bytes(),
              {p.name: p.read_bytes() for p in provider.backup_dir.glob("*.json")})
    monkeypatch.setattr(agy.spawn, "run", lambda *a, **k: pytest.fail("usage fetch"))
    capsys.readouterr()

    payload = provider.list_accounts(json_output=json_output)

    assert payload["error"] == "Antigravity Keychain and fallback file conflict"
    assert payload["activeAccountNumber"] is None
    assert [(a["number"], a["active"]) for a in payload["accounts"]] == [(1, False), (2, False)]
    assert all((a["usage"] or a.get("lastGoodUsage"))["scoped"] for a in payload["accounts"])
    out = capsys.readouterr().out
    if not json_output:
        assert "switching stays blocked" in out and "one@example.com" in out and ": 25%\n" in out
    assert before == (read_native(), fallback.read_bytes(),
                      {p.name: p.read_bytes() for p in provider.backup_dir.glob("*.json")})
    with pytest.raises(agy.AgyError, match="conflict"):
        provider.switch_to("1")


def test_leftover_fallback_of_the_same_login_is_moved_aside(provider):
    """agy writes the fallback file after one failed Keychain save and never removes it."""
    two_accounts(provider)
    fallback = Path.home() / agy._RELATIVE_AUTH
    leftover = auth("two@example.com", token={
        "access_token": "older-access", "refresh_token": "synthetic-refresh",
        "expiry": "1999-01-01T00:00:00Z"})
    provider._write(fallback, leftover)

    provider.switch_to("1")

    assert read_native()["id_token_email"] == "one@example.com"
    assert not fallback.exists()
    kept = provider.backup_dir / "stale-fallback.json"
    assert json.loads(kept.read_text()) == leftover

    provider.remove_account("2", assume_yes=True)  # its login goes with it
    assert not kept.exists()


def test_fallback_with_another_refresh_token_still_blocks(provider):
    two_accounts(provider)
    fallback = Path.home() / agy._RELATIVE_AUTH
    provider._write(fallback, auth("two@example.com", token={
        "access_token": "a", "refresh_token": "other-refresh"}))
    with pytest.raises(agy.AgyError, match="conflict"):
        provider.switch_to("1")
    assert fallback.exists()
    assert read_native()["id_token_email"] == "two@example.com"


def test_combined_list_json_keeps_the_conflict_warning(provider):
    from ccswap.json_output import provider_entry

    two_accounts(provider)
    provider._write(Path.home() / agy._RELATIVE_AUTH, auth("stale@example.com"))
    entry = provider_entry(providers.get("agy"), provider.list_payload())
    assert entry["error"] == "Antigravity Keychain and fallback file conflict"
    assert len(entry["accounts"]) == 2


def test_oversized_target_rejected_before_native_write(provider, monkeypatch):
    native(auth(future_field="s" * 3000))
    provider.add_account()
    native(auth("two@example.com"))
    monkeypatch.setattr(macos_keychain, "set_password", lambda *_: pytest.fail("unsafe write"))
    with pytest.raises(agy.AgyError, match="safe Keychain"):
        provider.switch_to("1")
    assert read_native()["id_token_email"] == "two@example.com"


@pytest.mark.parametrize("write_kind", ["deny", "noop", "timeout_after_write", "external"])
def test_write_outcomes_read_back_without_overwriting_external_state(provider, monkeypatch, write_kind):
    two_accounts(provider)
    original_set = macos_keychain.set_password
    writes = []

    def write(service, account, value):
        writes.append(value)
        if write_kind == "deny":
            raise macos_keychain.KeychainError("synthetic-refresh")
        if write_kind == "timeout_after_write":
            original_set(service, account, value)
            raise macos_keychain.KeychainError("synthetic-refresh")
        if write_kind == "external":
            original_set(service, account, json.dumps(auth("external@example.com")))

    monkeypatch.setattr(macos_keychain, "set_password", write)
    if write_kind == "timeout_after_write":
        provider.switch_to("1")
        assert read_native() == auth()
    else:
        with pytest.raises(agy.AgyError) as raised:
            provider.switch_to("1")
        assert "synthetic-refresh" not in str(raised.value)
        expected = "external@example.com" if write_kind == "external" else "two@example.com"
        assert read_native()["id_token_email"] == expected
    assert len(writes) == 1


def test_external_change_before_activation_is_preserved(provider, monkeypatch):
    two_accounts(provider)
    original_capture = provider._capture

    def capture(*args):
        number = original_capture(*args)
        native(auth("external@example.com"))
        return number

    monkeypatch.setattr(provider, "_capture", capture)
    with pytest.raises(agy.AgyError, match="externally"):
        provider.switch_to("1")
    assert read_native()["id_token_email"] == "external@example.com"


def test_scoped_usage_preserves_every_bucket_and_accepts_expired_refreshable_auth(provider):
    two_accounts(provider)
    payload = provider.usage_status(json_output=True)
    for account in payload["accounts"]:
        assert account["error"] is None
        assert len(account["usage"]["scoped"]) == 5
        assert set(account["usage"]) == {"scoped"}
        assert account["usage"]["scoped"][1]["pct"] == 25
        assert account["usage"]["scoped"][1]["window"] == "5h"


def test_usage_timeout_never_exceeds_budget_on_a_stalled_clock(provider, monkeypatch):
    two_accounts(provider)
    # (t + 45) - t rounds to 45.0000000000001 here; Windows' coarse clock often returns the same t twice.
    frozen = SimpleNamespace(monotonic=lambda: 1017.3252014074263, time=time.time, time_ns=time.time_ns)
    monkeypatch.setattr(agy, "time", frozen)
    timeouts = []

    def run(argv, **kwargs):
        timeouts.append(kwargs["timeout"])
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    monkeypatch.setattr(agy.spawn, "run", run)
    with pytest.raises(agy.AgyError):
        provider._invoke_usage("1", agy.Credential.parse(auth()), False)
    assert timeouts == [45]


@pytest.mark.parametrize("failure", ["exit", "timeout", "malformed"])
def test_inactive_refresh_persists_even_on_usage_failure(provider, monkeypatch, failure):
    two_accounts(provider)
    refreshed = auth()
    refreshed["token"]["refresh_token"] = "synthetic-rotated"
    monkeypatch.setenv("ANTIGRAVITY_API_KEY", "synthetic-must-not-inherit")

    def run(argv, **kwargs):
        env = kwargs["env"]
        assert env["USERPROFILE"] == env["HOME"]
        assert "ANTIGRAVITY_API_KEY" not in env
        assert env["SSH_TTY"] == "/dev/ccswap-usage"
        assert env["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"  # or each call starts an updater
        assert 0 < kwargs["timeout"] <= 45
        assert kwargs["stdin"] == subprocess.DEVNULL
        home = Path(env["HOME"])
        assert home == kwargs["cwd"]
        provider._write(home / agy._RELATIVE_AUTH, refreshed)
        if failure == "timeout":
            raise subprocess.TimeoutExpired(argv, 45, stderr="synthetic-refresh")
        return SimpleNamespace(returncode=1 if failure == "exit" else 0,
                               stdout="bad-json", stderr="synthetic-refresh")

    monkeypatch.setattr(agy.spawn, "run", run)
    with pytest.raises(agy.AgyError) as raised:
        provider._invoke_usage("1", agy.Credential.parse(auth()), False)
    assert "synthetic-refresh" not in str(raised.value)
    assert json.loads(provider._credential_path("1").read_text()) == refreshed
    assert read_native()["id_token_email"] == "two@example.com"


def test_active_usage_recaptures_native_refresh(provider, monkeypatch):
    native(auth())
    provider.add_account()
    refreshed = auth()
    refreshed["token"]["refresh_token"] = "synthetic-active-rotated"
    refreshed["token"]["access_token"] = "synthetic-new-access"

    def run(*args, **kwargs):
        env = kwargs["env"]
        assert env["HOME"] != str(Path.home())
        assert env["USERPROFILE"] == env["HOME"]
        assert env["SSH_TTY"] == "/dev/ccswap-usage"
        assert kwargs["stdin"] == subprocess.DEVNULL
        provider._write(Path(env["HOME"]) / agy._RELATIVE_AUTH, refreshed)
        return SimpleNamespace(returncode=0, stdout=json.dumps(quota()))

    monkeypatch.setattr(agy.spawn, "run", run)
    provider.usage_status()
    assert read_native() == refreshed
    assert json.loads(provider._credential_path("1").read_text()) == refreshed
    # A subsequent snapshot must not roll the saved or native login back.
    provider.accounts_snapshot(fetch=set())
    assert read_native() == refreshed
    assert json.loads(provider._credential_path("1").read_text()) == refreshed


def test_saved_refresh_conflict_keeps_both_versions(provider, monkeypatch):
    two_accounts(provider)
    external = auth(future_field="external-write")
    refreshed = auth(future_field="refreshed")

    def run(*args, **kwargs):
        provider._write(provider._credential_path("1"), external)
        provider._write(Path(kwargs["env"]["HOME"]) / agy._RELATIVE_AUTH, refreshed)
        return SimpleNamespace(returncode=0, stdout=json.dumps(quota()))

    monkeypatch.setattr(agy.spawn, "run", run)
    with pytest.raises(agy.AgyError, match="recovery"):
        provider._invoke_usage("1", agy.Credential.parse(auth()), False)
    assert json.loads(provider._credential_path("1").read_text()) == external
    recovery = list(provider.backup_dir.glob("refresh-conflict-1-*.json"))
    assert len(recovery) == 1
    assert json.loads(recovery[0].read_text()) == refreshed


def test_saved_refresh_with_only_expires_in_drift_is_not_a_conflict(provider, monkeypatch):
    two_accounts(provider)
    external = auth()
    external["token"].update(access_token="external-access", expires_in=3599,
                             expiry="2030-01-01T00:00:00Z")
    refreshed = auth()
    refreshed["token"].update(access_token="child-access", expires_in=3598,
                              expiry="2030-01-01T00:00:10Z")

    def run(*args, **kwargs):
        provider._write(provider._credential_path("1"), external)
        provider._write(Path(kwargs["env"]["HOME"]) / agy._RELATIVE_AUTH, refreshed)
        return SimpleNamespace(returncode=0, stdout=json.dumps(quota()))

    monkeypatch.setattr(agy.spawn, "run", run)
    provider._invoke_usage("1", agy.Credential.parse(auth()), False)
    assert not list(provider.backup_dir.glob("refresh-conflict-1-*.json"))
    assert json.loads(provider._credential_path("1").read_text()) == refreshed


@pytest.mark.parametrize("failure", ["missing", "malformed", "write"])
def test_failed_refresh_persistence_retains_private_child_state(provider, monkeypatch, tmp_path, failure):
    two_accounts(provider)
    monkeypatch.setattr(agy.tempfile, "tempdir", str(tmp_path))
    refreshed = auth()
    refreshed["token"]["refresh_token"] = "synthetic-recovery-only"
    child_files = []
    saved_path = provider._credential_path("1")
    write = provider._write

    def run(*args, **kwargs):
        child_file = Path(kwargs["env"]["HOME"]) / agy._RELATIVE_AUTH
        child_files.append(child_file)
        write(child_file, refreshed)
        if failure == "missing":
            saved_path.unlink()
        elif failure == "malformed":
            saved_path.write_text("{")
        else:
            def fail_saved_write(path, document):
                if path == saved_path:
                    raise agy.AgyError("Cannot save Antigravity account data")
                return write(path, document)
            monkeypatch.setattr(provider, "_write", fail_saved_write)
        return SimpleNamespace(returncode=0, stdout=json.dumps(quota()))

    monkeypatch.setattr(agy.spawn, "run", run)
    with pytest.raises(agy.AgyError) as raised:
        provider._invoke_usage("1", agy.Credential.parse(auth()), False)
    assert child_files[0].exists(), "the only refreshed credential copy must survive"
    assert json.loads(child_files[0].read_text()) == refreshed
    if os.name != "nt":
        assert child_files[0].stat().st_mode & 0o777 == 0o600
    assert str(child_files[0]) in str(raised.value)
    assert "synthetic-recovery-only" not in str(raised.value)
    assert read_native()["id_token_email"] == "two@example.com"


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable PATH lookup")
def test_usage_resolves_relative_path_before_changing_directory(provider, monkeypatch, tmp_path):
    two_accounts(provider)
    executable = tmp_path / "bin" / "agy"
    executable.parent.mkdir()
    executable.write_text(f"#!{sys.executable}\nprint({json.dumps(quota())!r})\n")
    executable.chmod(0o700)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(agy.shutil, "which", lambda name: "bin/agy")
    monkeypatch.setattr(agy.spawn, "run", subprocess.run)
    result = provider._invoke_usage("1", agy.Credential.parse(auth()), False)
    assert len(result["scoped"]) == 5


def test_unknown_window_is_kept_and_cached(provider):
    document = quota()
    document["command"]["data"]["groups"][0]["buckets"][0]["window"] = "daily"
    windows = agy.parse_usage(document)["scoped"]
    assert len(windows) == 5 and windows[0]["window"] == "daily"
    native(auth())
    provider.add_account()
    provider._write(provider.backup_dir / "usage-1.json", {"lastGood": {"scoped": windows}})
    provider.accounts_snapshot(fetch=set())  # cache validation accepts it


@pytest.mark.parametrize("bad", ["", None, 5])
def test_malformed_window_is_rejected(bad):
    document = quota()
    document["command"]["data"]["groups"][0]["buckets"][0]["window"] = bad
    with pytest.raises(agy.AgyError, match="quota"):
        agy.parse_usage(document)


def test_old_cli_without_usage_subcommand_falls_back_to_print_mode(provider, monkeypatch):
    calls = []

    def run(argv, **kwargs):
        calls.append((argv[1:], kwargs["timeout"]))
        if argv[1] == "usage":
            return SimpleNamespace(returncode=2, stdout="", stderr='error: unexpected argument "usage"\n')
        return SimpleNamespace(returncode=0, stdout=json.dumps(quota()), stderr="")

    monkeypatch.setattr(agy.spawn, "run", run)
    native(auth())
    provider.add_account()
    assert len(provider.accounts_snapshot().accounts[0].usage.last_good["scoped"]) == 5
    assert [argv for argv, _ in calls] == [["usage", "--json"], ["-p", "/usage", "--output-format", "json"]]
    assert calls[1][1] <= calls[0][1]


def test_other_usage_failure_does_not_fall_back(provider, monkeypatch):
    calls = []

    def run(argv, **kwargs):
        calls.append(argv[1:])
        return SimpleNamespace(returncode=1, stdout="", stderr="please sign in")

    monkeypatch.setattr(agy.spawn, "run", run)
    native(auth())
    provider.add_account()
    assert provider.accounts_snapshot().accounts[0].usage.last_error == "Antigravity usage command failed"
    assert calls == [["usage", "--json"]]


@pytest.mark.parametrize("bad", [True, -0.1, 1.01, float("nan"), "0.5", None])
def test_malformed_quota_fraction_is_rejected(bad):
    document = quota()
    document["command"]["data"]["groups"][0]["buckets"][0]["remaining_fraction"] = bad
    with pytest.raises(agy.AgyError, match="quota"):
        agy.parse_usage(document)


def test_list_json_row_gives_unknown_window_no_length_or_weekly_pace(provider, monkeypatch, capsys, provider_factory):
    document = quota()
    document["command"]["data"]["groups"][0]["buckets"][0].update(window="daily", remaining_fraction=0.1)
    monkeypatch.setattr(agy.spawn, "run", lambda argv, **kw: SimpleNamespace(
        returncode=0, stdout=json.dumps(document), stderr=""))
    native(auth())
    provider.add_account()
    capsys.readouterr()
    provider_factory("agy", lambda debug=False: provider)
    cli._provider_command(providers.get("agy"), ["list", "--json"])
    row = json.loads(capsys.readouterr().out)["accounts"][0]
    daily = next(w for w in row["windows"] if w["id"].endswith("/daily"))
    assert daily["durationS"] is None and "aheadOfPace" not in daily and "expectedPct" not in daily
    weekly = next(w for w in row["windows"] if w["id"] == "Claude and GPT models/Claude and GPT models-weekly/weekly")
    assert weekly["durationS"] == 7 * 24 * 3600
    scoped = next(w for w in row["usage"]["scoped"] if w["window"] == "daily")
    assert "aheadOfPace" not in scoped and "expectedPct" not in scoped


def test_cli_json_includes_usage_and_safe_error_envelope(provider, monkeypatch, capsys, provider_factory):
    two_accounts(provider)
    capsys.readouterr()
    provider_factory("agy", lambda debug=False: provider)
    cli._provider_command(providers.get("agy"), ["list", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert payload["schemaVersion"] == 1
    row = payload["accounts"][0]
    assert row["usageStatus"] == "ok" and "usageFetchedAt" in row
    assert len(row["usage"]["scoped"]) == 5
    assert row["usage"]["scoped"][1]["window"] == "5h"
    assert "resets_at" not in row["usage"]["scoped"][1]
    with pytest.raises(SystemExit) as raised:
        cli._provider_command(providers.get("agy"), ["switch", "missing", "--json"])
    assert raised.value.code == 1
    output = capsys.readouterr()
    assert json.loads(output.out)["error"]["type"] == "AgyError"
    assert "synthetic-access" not in output.out + output.err


@pytest.mark.parametrize("diagnostic", [
    "Antigravity CLI is not installed",
    "Antigravity usage command failed",
    "Antigravity usage command failed or timed out",
    "Antigravity returned invalid quota JSON",
    "Antigravity returned invalid or unavailable quota data",
    "Antigravity usage unavailable",
])
def test_known_usage_diagnostics_survive_cooldown_in_cli(provider, monkeypatch, capsys, diagnostic, provider_factory):
    native(auth())
    provider.add_account()
    capsys.readouterr()
    attempts = []

    def fail_usage(*args, **kwargs):
        attempts.append(args)
        raise agy.AgyError(diagnostic)

    monkeypatch.setattr(provider, "_invoke_usage", fail_usage)
    provider_factory("agy", lambda debug=False: provider)
    cli._provider_command(providers.get("agy"), ["usage"])
    assert diagnostic in capsys.readouterr().out
    for _ in range(2):
        cli._provider_command(providers.get("agy"), ["usage", "--json"])
        assert json.loads(capsys.readouterr().out)["accounts"][0]["error"] == diagnostic
        cli._provider_command(providers.get("agy"), ["usage"])
        assert diagnostic in capsys.readouterr().out
    assert len(attempts) == 1


def test_missing_cli_usage_keeps_install_hint_during_cooldown(provider, monkeypatch, capsys, provider_factory):
    native(auth())
    provider.add_account()
    capsys.readouterr()
    lookups = []

    def missing_cli(name):
        lookups.append(name)
        return None

    monkeypatch.setattr(agy.shutil, "which", missing_cli)
    monkeypatch.setattr(agy.spawn, "run", lambda *args, **kwargs: pytest.fail("missing CLI started"))
    provider_factory("agy", lambda debug=False: provider)
    for _ in range(2):
        cli._provider_command(providers.get("agy"), ["usage", "--json"])
        diagnostic = json.loads(capsys.readouterr().out)["accounts"][0]["error"]
        assert "Antigravity CLI is not installed" in diagnostic
        assert "Install" in diagnostic
        assert "https://antigravity.google/docs/getting-started/" in diagnostic
        cli._provider_command(providers.get("agy"), ["usage"])
        assert diagnostic in capsys.readouterr().out
    assert lookups == ["agy"]


def test_unknown_usage_diagnostic_is_not_persisted(provider, monkeypatch):
    native(auth())
    provider.add_account()

    def fail_usage(*args, **kwargs):
        raise agy.AgyError("synthetic-unrecognized-error")

    monkeypatch.setattr(provider, "_invoke_usage", fail_usage)
    assert provider.accounts_snapshot().accounts[0].usage.last_error == "synthetic-unrecognized-error"
    assert provider.accounts_snapshot().accounts[0].usage.last_error == "Antigravity usage unavailable"
    assert "synthetic-unrecognized-error" not in (provider.backup_dir / "usage-1.json").read_text()


def test_cli_subprocess_file_backend_round_trip(tmp_path):
    home = tmp_path / "child-home"
    native_path = home / agy._RELATIVE_AUTH
    agy._private_dir(native_path.parent)
    agy.atomic_write_text(native_path, json.dumps(auth()))
    env = {"HOME": str(home), "USERPROFILE": str(home), "SSH_TTY": "/dev/synthetic",
           "PATH": os.environ.get("PATH", ""), "TERM": "dumb", "NO_COLOR": "1",
           "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}

    def command(*args):
        result = subprocess.run([sys.executable, "-m", "ccswap", "agy", *args],
                                cwd=tmp_path, env=env, capture_output=True, text=True, timeout=15)
        assert result.returncode == 0, result.stderr
        return result.stdout

    command("add")
    agy.atomic_write_text(native_path, json.dumps(auth("two@example.com")))
    command("add")
    assert json.loads(command("switch", "1", "--json"))["to"]["email"] == "one@example.com"
    assert json.loads(native_path.read_text()) == auth()
    assert json.loads(command("status", "--json"))["activeAccountNumber"] == 1
    command("remove", "2", "--yes")
    assert json.loads(native_path.read_text()) == auth()


@pytest.mark.parametrize("mode", ["adc", "gemini"])
def test_non_account_auth_modes_refuse_shared_switch(provider, monkeypatch, mode):
    two_accounts(provider)
    if mode == "adc":
        monkeypatch.setenv("AGY_ADC_AUTH", "true")
    else:
        provider._write(Path.home() / agy._RELATIVE_AUTH.parent / "settings.json", {"modelProvider": "gemini"})
    with pytest.raises(agy.AgyError, match="authentication|API-key"):
        provider.switch_to("1")
    assert read_native()["id_token_email"] == "two@example.com"


@pytest.mark.parametrize("cached", [
    {"fetchedAt": True}, {"attemptedAt": float("inf")},
    {"lastGood": {"scoped": [{"pct": "bad"}]}},
    {"error": "synthetic-secret-cannot-be-rendered"},
])
def test_malformed_usage_cache_fails_closed(provider, cached):
    native(auth())
    provider.add_account()
    provider._write(provider.backup_dir / "usage-1.json", cached)
    with pytest.raises(agy.AgyError, match="usage cache"):
        provider.accounts_snapshot(fetch=set())


def test_five_hour_scoped_quota_has_no_weekly_pace_and_healthy_compact_rows(provider):
    from ccswap.models import AccountSnapshot
    from ccswap.usage_store import UsageEntry
    from tests.test_tui import card, mini

    usage = agy.parse_usage(quota())
    usage["scoped"] = [dict(usage["scoped"][1], pct=80, resets_at="2030-01-01T00:00:00Z")]
    account = AccountSnapshot("1", "one@example.com", "Antigravity", "", False, "oauth", True,
                              UsageEntry(last_good=usage, fetched_at=1_893_455_400))
    assert "ahead" not in card(account, 100, now=1_893_455_400, provider="agy").plain
    compact = mini(account, 1_893_455_400, provider="agy").plain
    group_row = next(line for line in compact.splitlines() if "Gemini Models" in line)
    assert "5h" in group_row and "80%" in group_row
    assert "usage unavailable" not in compact


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_size", [(110, 48), (80, 32)])
async def test_dashboard_agy_manual_switch_add_remove_and_scoped_quotas(provider, tmp_path, monkeypatch, terminal_size):
    from textual.widgets import ListView
    from ccswap.tui.app import CswapApp
    from ccswap.tui.widgets import AccountItem, AccountsPanel
    from tests.test_tui import FakeSwitcher, settle

    two_accounts(provider)
    monkeypatch.setattr("ccswap.claude_integration.mod_installed", lambda: False)
    app = CswapApp(FakeSwitcher([], tmp_path), codex_switcher=FakeSwitcher([], tmp_path),
                   agy_switcher=provider)
    app.title = "ccswap · synthetic test data"
    async with app.run_test(size=terminal_size) as pilot:
        await settle(pilot)
        panel = app.screen.query_one(AccountsPanel).render_text().plain
        assert "Antigravity" in panel
        # One row per model group, its 5h and weekly windows side by side.
        assert any("Gemini Models" in line and "5h" in line for line in panel.splitlines())
        assert "usage unavailable" not in panel
        screen = app.screen
        assert all(action != "auto:agy" for _, action in screen._auto_entries())
        assert all(not action.startswith("disable:agy:") for _, action in screen._disable_entries())
        assert any(action == "add-login:agy" for _, action in screen._add_entries())
        app.save_screenshot("agy-dashboard.svg", path=str(tmp_path))
        app.apply_view("agy")
        await pilot.press("s")
        await settle(pilot)
        listing = app.screen.query_one("#accounts", ListView)
        assert isinstance(listing.highlighted_child, AccountItem)
        assert listing.highlighted_child.provider == "agy"
        assert app.screen.check_action("switch_best", ()) is False
        await pilot.press("b")
        await settle(pilot)
        assert read_native()["id_token_email"] == "two@example.com"
        await pilot.press("up")
        await pilot.pause()
        assert listing.highlighted_child.number == "1"
        screenshot = app.save_screenshot("agy-switch.svg", path=str(tmp_path))
        assert Path(screenshot).is_file()
        await pilot.press("enter")
        await settle(pilot)
        await pilot.press("y")  # Antigravity restarts: Switch asks first
        await settle(pilot)
        assert read_native()["id_token_email"] == "one@example.com"
        app.do_switch_best("agy")
        app.do_toggle_disabled("agy", "1")
        app.open_auto("agy")
        assert app.screen is screen
        encoded = "go-keyring-base64:" + base64.b64encode(
            json.dumps(auth("three@example.com")).encode()
        ).decode()
        macos_keychain.set_password("gemini", "antigravity", encoded)
        app.do_add_current("agy")
        await pilot.pause()
        await pilot.press("y")
        await settle(pilot)
        assert provider._roster()["accounts"]["3"]["email"] == "three@example.com"
        app.save_screenshot("agy-add-encoded.svg", path=str(tmp_path))
        await pilot.press("escape")
        app.confirm_remove("agy", next(
            a for a in provider.accounts_snapshot().accounts if a.number == "3"))
        await pilot.pause()
        await pilot.press("y")
        await settle(pilot)
        assert "3" not in provider._roster()["accounts"]
        assert macos_keychain.get_password("gemini", "antigravity") == encoded


def test_inactive_scoped_quota_keeps_each_group_when_one_is_exhausted(provider):
    from tests.test_tui import mini

    two_accounts(provider)
    account = provider.accounts_snapshot().accounts[0]
    windows = account.usage.last_good["scoped"]
    windows[0]["pct"] = 100
    rendered = mini(account, 0, provider="agy").plain
    groups = list(dict.fromkeys(window["group"] for window in windows))
    # One row per model group (its 5h and weekly side by side), each once.
    assert len(rendered.splitlines()) == len(groups) + 1
    assert "100%" in rendered
    for line in rendered.splitlines()[1:]:
        assert sum(group in line for group in groups) == 1


def test_snapshot_bounds_total_subprocess_time_and_rotates_persisted_order(provider, monkeypatch):
    two_accounts(provider)
    native(auth("three@example.com"))
    provider.add_account()
    clock = [1000.0]
    monkeypatch.setattr(agy.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(agy.time, "time", lambda: clock[0])
    calls = []

    def run(argv, **kwargs):
        email = (read_native()["id_token_email"] if kwargs["env"]["HOME"] == str(Path.home()) else
                 json.loads((Path(kwargs["env"]["HOME"]) / agy._RELATIVE_AUTH).read_text())["id_token_email"])
        calls.append((email, kwargs["timeout"]))
        clock[0] += kwargs["timeout"]
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(agy.spawn, "run", run)
    snapshot = provider.accounts_snapshot()
    assert [call[0] for call in calls] == ["one@example.com"]
    assert sum(call[1] for call in calls) <= 45
    assert [account.number for account in snapshot.accounts] == ["1", "2", "3"]
    assert snapshot.accounts[1].usage.last_attempt_at is None
    assert snapshot.accounts[1].usage.last_error is None
    clock[0] += 61
    agy.AgyAccountSwitcher().accounts_snapshot()
    clock[0] += 61
    agy.AgyAccountSwitcher().accounts_snapshot()
    assert [call[0] for call in calls] == ["one@example.com", "two@example.com", "three@example.com"]


def test_snapshot_passes_remaining_budget_and_preserves_fetch_selection(provider, monkeypatch):
    two_accounts(provider)
    clock = [100.0]
    monkeypatch.setattr(agy.time, "monotonic", lambda: clock[0])
    calls = []

    def run(argv, **kwargs):
        calls.append(kwargs["timeout"])
        clock[0] += 30 if len(calls) == 1 else kwargs["timeout"]
        return SimpleNamespace(returncode=0, stdout=json.dumps(quota()))

    monkeypatch.setattr(agy.spawn, "run", run)
    provider.accounts_snapshot()
    assert calls == [45, 15]
    provider.accounts_snapshot(fetch={"2"})
    assert calls == [45, 15]


@pytest.mark.parametrize("active", [False, True])
def test_write_denial_after_refresh_keeps_durable_recovery(provider, monkeypatch, active):
    two_accounts(provider)
    if active:
        native(auth())
    write = provider._write
    refreshed = auth(future_field="only-refreshed-copy")
    child_files = []

    def run(*args, **kwargs):
        child_file = Path(kwargs["cwd"]) / agy._RELATIVE_AUTH
        child_files.append(child_file)
        assert provider._usage_cache("1")["recovery"]["path"] == str(child_file)
        assert kwargs["env"]["HOME"] == str(kwargs["cwd"])
        assert kwargs["env"]["SSH_TTY"] == "/dev/ccswap-usage"
        write(child_file, refreshed)

        def deny_backup(path, document):
            # The child's own home sits under the backup dir; deny only ccswap's files.
            if path.is_relative_to(provider.backup_dir) and not path.is_relative_to(kwargs["cwd"]):
                raise agy.AgyError("Cannot save Antigravity account data")
            write(path, document)

        monkeypatch.setattr(provider, "_write", deny_backup)
        return SimpleNamespace(returncode=0, stdout=json.dumps(quota()))

    monkeypatch.setattr(agy.spawn, "run", run)
    account = provider.accounts_snapshot(fetch={"1"}).accounts[0]
    assert account.switchable is False
    recovery = account.usage.recovery
    assert recovery is not None and recovery.path in account.usage.last_error
    assert json.loads(Path(recovery.path).read_text()) == refreshed
    assert Path(recovery.path) == child_files[0]
    # Once saving works again and no orphaned child could still run, the next pass finishes the job.
    monkeypatch.setattr(provider, "_write", write)
    later = time.time_ns() + 10**12
    monkeypatch.setattr(agy.time, "time_ns", lambda: later)
    monkeypatch.setattr(agy.spawn, "run", lambda *args, **kwargs: SimpleNamespace(
        returncode=0, stdout=json.dumps(quota())))
    healed = agy.AgyAccountSwitcher().accounts_snapshot(fetch={"1"}).accounts[0]
    assert healed.usage.recovery is None and healed.switchable is True
    assert json.loads(provider._credential_path("1").read_text()) == refreshed
    if active:
        assert read_native() == refreshed
    assert not child_files[0].exists()


def test_usage_refuses_to_launch_without_durable_intent(provider, monkeypatch):
    two_accounts(provider)
    write = provider._write

    def deny_journal(path, document):
        if path == provider.backup_dir / "usage-1.json":
            raise agy.AgyError("Cannot save Antigravity account data")
        write(path, document)

    monkeypatch.setattr(provider, "_write", deny_journal)
    monkeypatch.setattr(agy.spawn, "run", lambda *args, **kwargs: pytest.fail("unjournaled child"))
    with pytest.raises(agy.AgyError, match="Cannot save"):
        provider._invoke_usage("1", agy.Credential.parse(auth()), False)


@pytest.mark.parametrize("failure", ["conflict-marker", "clear-intent"])
def test_failed_journal_finalization_keeps_recovery_copy(provider, monkeypatch, failure):
    two_accounts(provider)
    refreshed = auth(future_field="latest")
    write = provider._write
    children = []

    def run(*args, **kwargs):
        child = Path(kwargs["cwd"]) / agy._RELATIVE_AUTH
        children.append(child)
        write(child, refreshed)
        if failure == "conflict-marker":
            write(provider._credential_path("1"), auth(future_field="external"))

        def deny_journal(path, document):
            if path == provider.backup_dir / "usage-1.json":
                raise agy.AgyError("Cannot save Antigravity account data")
            write(path, document)

        monkeypatch.setattr(provider, "_write", deny_journal)
        return SimpleNamespace(returncode=0, stdout=json.dumps(quota()))

    monkeypatch.setattr(agy.spawn, "run", run)
    with pytest.raises(agy.AgyError) as raised:
        provider._invoke_usage("1", agy.Credential.parse(auth()), False)
    pending = agy.AgyAccountSwitcher()._usage_cache("1")["recovery"]
    assert pending["path"] == str(children[0])
    assert pending["path"] in str(raised.value)
    assert json.loads(children[0].read_text()) == refreshed
    if failure == "clear-intent":
        assert json.loads(provider._credential_path("1").read_text()) == refreshed
    else:
        conflict = next(provider.backup_dir.glob("refresh-conflict-1-*.json"))
        assert json.loads(conflict.read_text()) == refreshed


def test_conflict_recovery_survives_temp_cleanup_failure(provider, monkeypatch):
    two_accounts(provider)
    refreshed = auth(future_field="rotated")
    cleanup = agy.tempfile.TemporaryDirectory.cleanup
    directories = []

    def run(*args, **kwargs):
        directories.append(Path(kwargs["cwd"]))
        provider._write(Path(kwargs["cwd"]) / agy._RELATIVE_AUTH, refreshed)
        provider._write(provider._credential_path("1"), auth(future_field="external"))
        return SimpleNamespace(returncode=0, stdout=json.dumps(quota()))

    def deny_cleanup(self):
        raise PermissionError("synthetic cleanup failure")

    monkeypatch.setattr(agy.spawn, "run", run)
    monkeypatch.setattr(agy.tempfile.TemporaryDirectory, "cleanup", deny_cleanup)
    with pytest.raises(agy.AgyError, match="Recovery") as raised:
        provider._invoke_usage("1", agy.Credential.parse(auth()), False)
    pending = provider._usage_cache("1")["recovery"]
    assert pending["path"] in str(raised.value)
    assert json.loads(Path(pending["path"]).read_text()) == refreshed
    monkeypatch.setattr(agy.tempfile.TemporaryDirectory, "cleanup", cleanup)
    for directory in directories:
        agy.shutil.rmtree(directory)


@pytest.mark.parametrize("slow_step", ["setup", "journal"])
def test_expired_setup_never_launches_or_marks_an_attempt(provider, monkeypatch, slow_step):
    two_accounts(provider)
    clock = [100.0]
    monkeypatch.setattr(agy.time, "monotonic", lambda: clock[0])
    write = provider._write

    def slow_write(path, document):
        write(path, document)
        if ((slow_step == "setup" and path.name == agy._RELATIVE_AUTH.name)
                or (slow_step == "journal" and document.get("recovery") is not None)):
            clock[0] += 50

    monkeypatch.setattr(provider, "_write", slow_write)
    monkeypatch.setattr(agy.spawn, "run", lambda *args, **kwargs: pytest.fail("expired child launched"))
    account = provider.accounts_snapshot(fetch={"1"}).accounts[0]
    assert account.usage.last_attempt_at is None
    assert account.usage.last_error is None
    assert account.usage.recovery is None
    restarted = agy.AgyAccountSwitcher().accounts_snapshot(fetch=set()).accounts[0]
    assert restarted.usage.recovery is None


def test_deadline_includes_setup_and_journal_time(provider, monkeypatch):
    two_accounts(provider)
    clock = [100.0]
    monkeypatch.setattr(agy.time, "monotonic", lambda: clock[0])
    write = provider._write
    calls = []

    def slow_write(path, document):
        write(path, document)
        if path.name == agy._RELATIVE_AUTH.name or document.get("recovery") is not None:
            clock[0] += 5

    def run(*args, **kwargs):
        calls.append(kwargs["timeout"])
        return SimpleNamespace(returncode=0, stdout=json.dumps(quota()))

    monkeypatch.setattr(provider, "_write", slow_write)
    monkeypatch.setattr(agy.spawn, "run", run)
    provider.accounts_snapshot(fetch={"1"})
    assert calls == [35]


def test_expired_journal_cleanup_failure_keeps_intent_without_attempt(provider, monkeypatch):
    two_accounts(provider)
    clock = [100.0]
    monkeypatch.setattr(agy.time, "monotonic", lambda: clock[0])
    write = provider._write

    def fail_clear(path, document):
        if path == provider.backup_dir / "usage-1.json":
            if document.get("recovery") is None:
                raise agy.AgyError("Cannot save Antigravity account data")
            clock[0] += 50
        write(path, document)

    monkeypatch.setattr(provider, "_write", fail_clear)
    monkeypatch.setattr(agy.spawn, "run", lambda *args, **kwargs: pytest.fail("expired child launched"))
    account = provider.accounts_snapshot(fetch={"1"}).accounts[0]
    assert account.usage.last_attempt_at is None
    pending = provider._usage_cache("1")
    assert pending.get("attemptedAt") is None and pending.get("error") is None
    assert account.usage.recovery is not None
    assert json.loads(Path(account.usage.recovery.path).read_text()) == auth()
    # The child never ran, so the kept copy matches the saved login and the next pass clears it.
    monkeypatch.setattr(provider, "_write", write)
    later = time.time_ns() + 10**12
    monkeypatch.setattr(agy.time, "time_ns", lambda: later)
    assert agy.AgyAccountSwitcher().accounts_snapshot(fetch=set()).accounts[0].switchable is True
    assert json.loads(provider._credential_path("1").read_text()) == auth()


def test_success_saves_then_clears_intent_before_temp_cleanup(provider, monkeypatch):
    two_accounts(provider)
    refreshed = auth(future_field="latest")
    write = provider._write
    children = []
    cleared = []

    def observe_write(path, document):
        if path == provider.backup_dir / "usage-1.json" and document.get("recovery") is None:
            assert json.loads(provider._credential_path("1").read_text()) == refreshed
            assert children[0].exists()
            cleared.append(path)
        write(path, document)

    def run(*args, **kwargs):
        child = Path(kwargs["cwd"]) / agy._RELATIVE_AUTH
        children.append(child)
        assert provider._usage_cache("1")["recovery"]["path"] == str(child)
        write(child, refreshed)
        return SimpleNamespace(returncode=0, stdout=json.dumps(quota()))

    monkeypatch.setattr(provider, "_write", observe_write)
    monkeypatch.setattr(agy.spawn, "run", run)
    assert provider._invoke_usage("1", agy.Credential.parse(auth()), False)["scoped"]
    assert cleared and not children[0].exists()
    assert agy.AgyAccountSwitcher()._usage_cache("1")["recovery"] is None


def test_queued_manual_switch_succeeds_after_bounded_refresh(provider, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from ccswap.locking import FileLock

    two_accounts(provider)
    for email in ("three@example.com", "four@example.com"):
        native(auth(email))
        provider.add_account()
    started, release, queued = Event(), Event(), Event()
    monkeypatch.setattr(agy, "_USAGE_TIMEOUT", 0.12)
    monkeypatch.setattr(agy.AgyAccountSwitcher, "_lock", lambda self: FileLock(self.lock_file, timeout=0.35))
    calls = []

    def run(argv, **kwargs):
        calls.append(kwargs["timeout"])
        started.set()
        assert release.wait(2)
        Event().wait(kwargs["timeout"])
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(agy.spawn, "run", run)

    def switch():
        queued.set()
        return agy.AgyAccountSwitcher().switch_to("1", json_output=True)

    with ThreadPoolExecutor(max_workers=2) as pool:
        refresh = pool.submit(provider.accounts_snapshot)
        assert started.wait(2)
        manual = pool.submit(switch)
        assert queued.wait(2)
        release.set()
        assert manual.result(timeout=3)["to"]["number"] == 1
        refresh.result(timeout=3)
    assert len(calls) == 1
    assert read_native()["id_token_email"] == "one@example.com"


def induce_recovery(provider, monkeypatch, failure="conflict"):
    two_accounts(provider)
    provider.accounts_snapshot()
    cache_path = provider.backup_dir / "usage-1.json"
    cached = json.loads(cache_path.read_text())
    cached["attemptedAt"] = 0
    provider._write(cache_path, cached)
    refreshed = auth(future_field="refreshed-recovery")

    def run(argv, **kwargs):
        provider._write(Path(kwargs["env"]["HOME"]) / agy._RELATIVE_AUTH, refreshed)
        if failure == "missing":
            provider._credential_path("1").unlink()
        elif failure == "malformed":
            provider._credential_path("1").write_text("{")
        else:
            provider._write(provider._credential_path("1"), auth(future_field="external"))
        return SimpleNamespace(returncode=0, stdout=json.dumps(quota()))

    monkeypatch.setattr(agy.spawn, "run", run)
    return provider.accounts_snapshot(fetch={"1"}).accounts[0]


@pytest.mark.parametrize("failure", ["conflict", "missing", "malformed"])
def test_recovery_survives_cooldown_and_missing_saved_file(provider, monkeypatch, failure):
    first = induce_recovery(provider, monkeypatch, failure)
    assert first.switchable is False
    assert first.usage.recovery is not None
    recovery_path = first.usage.recovery.path
    assert Path(recovery_path).is_absolute() and Path(recovery_path).is_file()
    monkeypatch.setattr(agy.spawn, "run", lambda *args, **kwargs: pytest.fail("pending recovery refetched"))
    monkeypatch.setattr(agy.time, "time", lambda: first.usage.last_attempt_at + 100)
    native(auth(future_field="native-newer"))
    fresh = agy.AgyAccountSwitcher()
    account = fresh.accounts_snapshot(fetch={"1"}).accounts[0]
    assert account.usage.recovery == first.usage.recovery
    assert recovery_path in account.usage.last_error
    assert account.usage.last_good == first.usage.last_good
    assert account.switchable is False
    with pytest.raises(agy.AgyError, match="Recovery"):
        fresh.switch_to("1", json_output=True)
    assert Path(recovery_path).is_file()


def test_explicit_add_clears_only_matching_recovery_and_incidental_capture_preserves_it(provider, monkeypatch):
    first = induce_recovery(provider, monkeypatch)
    cache_path = provider.backup_dir / "usage-1.json"
    before = json.loads(cache_path.read_text())
    native(auth(future_field="signed-in"))
    provider.switch_to("2", json_output=True)
    assert json.loads(cache_path.read_text()) == before
    provider.add_account()
    assert json.loads(cache_path.read_text()) == before
    native(auth(future_field="signed-in"))
    provider.add_account()
    healed = agy.AgyAccountSwitcher().accounts_snapshot(fetch=set()).accounts[0]
    assert healed.switchable is True
    assert healed.usage.recovery is None
    assert healed.usage.last_error is None
    assert Path(first.usage.recovery.path).is_file()


def test_failed_explicit_add_preserves_recovery(provider, monkeypatch):
    first = induce_recovery(provider, monkeypatch)
    native(auth(future_field="signed-in"))
    before = (provider.backup_dir / "usage-1.json").read_text()
    write = provider._write

    def fail_roster(path, document):
        if path == provider.sequence_file:
            raise agy.AgyError("Cannot save Antigravity account data")
        write(path, document)

    monkeypatch.setattr(provider, "_write", fail_roster)
    with pytest.raises(agy.AgyError, match="Cannot save"):
        provider.add_account()
    assert (provider.backup_dir / "usage-1.json").read_text() == before
    assert Path(first.usage.recovery.path).is_file()


@pytest.mark.parametrize("metadata", ["secret", {}, {"kind": "raw-secret", "path": "/tmp/file"},
    {"kind": "refresh-conflict", "path": "relative"},
    {"kind": "refresh-conflict", "path": "/tmp/bad\x1bpath"},
    {"kind": "refresh-conflict", "path": 123}])
def test_malformed_recovery_metadata_fails_without_leaking(provider, metadata):
    native(auth())
    provider.add_account()
    provider._write(provider.backup_dir / "usage-1.json", {"recovery": metadata})
    with pytest.raises(agy.AgyError) as raised:
        provider.accounts_snapshot(fetch=set())
    assert str(raised.value) == "Invalid Antigravity usage cache"


def access_only_refresh(email="one@example.com"):
    """A copy of the saved login that a second refresh of the same grant would write."""
    document = auth(email)
    document["token"].update(access_token="child-access", expires_in=3598,
                             expiry="2030-01-01T00:00:10Z")
    return document


def conflict_marker(provider, copy):
    """Usage cache for account 1 pointing at a refresh-conflict copy; ``copy`` may be raw text."""
    recovery = provider.backup_dir / "refresh-conflict-1-1.json"
    if isinstance(copy, dict):
        provider._write(recovery, copy)
    elif copy is not None:
        recovery.write_text(copy)
    marker = {"kind": "refresh-conflict", "path": str(recovery.absolute())}
    provider._write(provider.backup_dir / "usage-1.json", {
        "recovery": marker, "error": "Antigravity usage unavailable",
        "attemptedAt": 1.0, "fetchedAt": 1.0})
    return recovery, marker


def test_conflict_marker_matching_saved_login_clears_on_next_poll(provider):
    two_accounts(provider)
    recovery, _ = conflict_marker(provider, access_only_refresh())
    account = agy.AgyAccountSwitcher().accounts_snapshot(fetch={"1"}).accounts[0]
    assert account.usage.recovery is None
    assert account.usage.last_error is None
    assert account.usage.last_good is not None and account.usage.fetched_at > 1.0
    assert account.switchable is True
    stored = json.loads((provider.backup_dir / "usage-1.json").read_text())
    assert stored["recovery"] is None and stored["error"] is None
    assert json.loads(provider._credential_path("1").read_text()) == auth()
    assert recovery.is_file()


@pytest.mark.parametrize("copy", ["rotated", "foreign", "missing", "malformed"])
def test_conflict_marker_without_a_matching_copy_stays(provider, monkeypatch, copy):
    two_accounts(provider)
    if copy == "rotated":
        document = access_only_refresh()
        document["token"]["refresh_token"] = "synthetic-rotated-elsewhere"
    elif copy == "foreign":
        document = access_only_refresh("two@example.com")
    else:
        document = None if copy == "missing" else "{"
    _, marker = conflict_marker(provider, document)
    before = (provider.backup_dir / "usage-1.json").read_text()
    monkeypatch.setattr(agy.spawn, "run", lambda *args, **kwargs: pytest.fail("blocked account refetched"))
    account = agy.AgyAccountSwitcher().accounts_snapshot(fetch={"1"}).accounts[0]
    assert account.usage.recovery == agy.UsageRecovery(**marker)
    assert "ccswap agy add" in account.usage.last_error
    assert account.switchable is False
    assert (provider.backup_dir / "usage-1.json").read_text() == before


def test_persistence_marker_in_grace_window_ignores_conflict_self_heal(provider, monkeypatch):
    two_accounts(provider)
    home = interrupted_fetch(provider, access_only_refresh(), age=1)
    blocked(provider, monkeypatch)
    assert home.exists()


def test_full_and_compact_cards_show_recovery_with_cached_quota(provider, monkeypatch):
    from tests.test_tui import card, mini

    account = induce_recovery(provider, monkeypatch)
    assert account.usage.last_good is not None
    for text in (card(account, 100, provider="agy").plain, mini(account, 0, provider="agy").plain):
        assert "Recovery required" in text
        assert "ccswap agy add" in text
        assert account.usage.recovery.path in text
        assert "Gemini Models" in text


@pytest.mark.asyncio
@pytest.mark.parametrize("active", [False, True])
async def test_dashboard_shows_pending_recovery_with_cached_quota(provider, monkeypatch, tmp_path, active):
    from ccswap.tui.app import CswapApp
    from ccswap.tui.widgets import AccountsPanel
    from tests.test_tui import FakeSwitcher, settle

    account = induce_recovery(provider, monkeypatch)
    if active:
        native(auth())
    monkeypatch.setattr("ccswap.claude_integration.mod_installed", lambda: False)
    app = CswapApp(FakeSwitcher([], tmp_path), codex_switcher=FakeSwitcher([], tmp_path),
                   agy_switcher=provider)
    app.title = "ccswap · synthetic recovery test data"
    async with app.run_test(size=(120, 48)) as pilot:
        await settle(pilot)
        panel = app.screen.query_one(AccountsPanel).render_text().plain
        assert "Recovery required" in panel and "ccswap agy add" in panel
        assert account.usage.recovery.path in panel
        assert "Gemini Models" in panel
        app.save_screenshot(f"agy-recovery-{'full' if active else 'compact'}.svg", path=str(tmp_path))


def test_child_home_lives_beside_saved_accounts(provider, monkeypatch):
    two_accounts(provider)
    seen = []

    def run(*args, **kwargs):
        seen.append(Path(kwargs["cwd"]))
        journal = provider._usage_cache("1")["recovery"]
        assert Path(journal["path"]) == seen[0] / agy._RELATIVE_AUTH
        return SimpleNamespace(returncode=0, stdout=json.dumps(quota()))

    monkeypatch.setattr(agy.spawn, "run", run)
    provider._invoke_usage("1", agy.Credential.parse(auth()), False)
    assert seen[0].parent == provider.backup_dir
    assert not seen[0].exists()


def interrupted_fetch(provider, copy, *, age=1000, root=None):
    """The state a usage fetch leaves when it is killed while agy runs."""
    import tempfile

    home = Path(tempfile.mkdtemp(prefix="ccswap-agy-", dir=root or provider.backup_dir))
    retained = home / agy._RELATIVE_AUTH
    if copy is not None:
        provider._write(retained, copy)
        now = time.time()
        os.utime(provider._credential_path("1"), (now - age - 10, now - age - 10))
        os.utime(retained, (now - age, now - age))
    provider._write(provider.backup_dir / "usage-1.json", {
        "recovery": {"kind": "refresh-persistence", "path": str(retained)},
        "error": None, "attemptedAt": 1.0, "fetchedAt": 1.0})
    return home


def blocked(provider, monkeypatch):
    monkeypatch.setattr(agy.spawn, "run", lambda *args, **kwargs: pytest.fail("blocked account refetched"))
    account = agy.AgyAccountSwitcher().accounts_snapshot(fetch={"1"}).accounts[0]
    assert account.usage.recovery.kind == "refresh-persistence"
    assert "ccswap agy add" in account.usage.last_error
    assert account.switchable is False
    return account


@pytest.mark.parametrize("rotated", [False, True])
def test_interrupted_fetch_heals_and_fetches_again(provider, monkeypatch, rotated):
    two_accounts(provider)
    copy = auth()
    if rotated:
        copy["token"]["refresh_token"] = "synthetic-rotated-before-kill"
    home = interrupted_fetch(provider, copy)
    account = agy.AgyAccountSwitcher().accounts_snapshot(fetch={"1"}).accounts[0]
    assert account.usage.recovery is None
    assert account.usage.last_error is None
    assert account.usage.last_good is not None and account.usage.fetched_at > 1.0
    assert account.switchable is True
    assert json.loads(provider._credential_path("1").read_text()) == copy
    assert not home.exists()


@pytest.mark.parametrize("copy", [None, "foreign", "fresh"])
def test_interrupted_fetch_without_a_usable_copy_stays_blocked(provider, monkeypatch, copy):
    two_accounts(provider)
    saved = provider._credential_path("1").read_text()
    # "fresh": an orphaned agy child may still be about to rotate the copy.
    home = interrupted_fetch(provider, None if copy is None else auth("two@example.com") if copy == "foreign"
                             else auth(future_field="child-still-running"), age=1 if copy == "fresh" else 1000)
    blocked(provider, monkeypatch)
    assert provider._credential_path("1").read_text() == saved
    assert home.exists()


def test_login_captured_after_the_kill_is_never_rolled_back(provider, monkeypatch):
    native(auth())
    provider.add_account()
    native(auth("two@example.com"))
    provider.add_account()
    native(auth())
    interrupted_fetch(provider, auth())  # killed while account 1 was active
    rotated = auth()
    rotated["token"]["refresh_token"] = "synthetic-rotated-in-keychain"
    native(rotated)
    provider.switch_to("2", json_output=True)  # captures the rotated login into account 1
    assert json.loads(provider._credential_path("1").read_text()) == rotated
    blocked(provider, monkeypatch)
    assert json.loads(provider._credential_path("1").read_text()) == rotated


def test_failed_marker_clear_finishes_on_the_next_pass(provider, monkeypatch):
    two_accounts(provider)
    copy = auth()
    copy["token"]["refresh_token"] = "synthetic-rotated-before-kill"
    home = interrupted_fetch(provider, copy)
    write = provider._write

    def deny_clear(path, document):
        if path == provider.backup_dir / "usage-1.json" and document.get("recovery") is None:
            raise agy.AgyError("Cannot save Antigravity account data")
        write(path, document)

    original = agy.AgyAccountSwitcher._write
    monkeypatch.setattr(agy.AgyAccountSwitcher, "_write", lambda self, path, document: deny_clear(path, document))
    first = agy.AgyAccountSwitcher().accounts_snapshot(fetch=set()).accounts[0]
    assert first.usage.recovery is not None
    assert json.loads(provider._credential_path("1").read_text()) == copy
    monkeypatch.setattr(agy.AgyAccountSwitcher, "_write", original)
    later = time.time_ns() + 10**12
    monkeypatch.setattr(agy.time, "time_ns", lambda: later)
    healed = agy.AgyAccountSwitcher().accounts_snapshot(fetch=set()).accounts[0]
    assert healed.usage.recovery is None and healed.switchable is True
    assert not home.exists()


def test_reconcile_deletes_only_its_own_child_home(provider, monkeypatch, tmp_path):
    two_accounts(provider)
    home = interrupted_fetch(provider, auth(), root=tmp_path)
    account = agy.AgyAccountSwitcher().accounts_snapshot(fetch=set()).accounts[0]
    assert account.usage.recovery is None
    assert (home / agy._RELATIVE_AUTH).exists()


def test_menu_bar_row_names_the_recovery_step(provider, monkeypatch):
    from ccswap import menubar_controller

    account = induce_recovery(provider, monkeypatch)
    row = menubar_controller._account_row(account, time.time(), "Antigravity")
    assert row["note"] == "Recovery required: run ccswap agy add"


def _quota_by_account(provider, remaining):
    """Usage child answering per identity from its isolated HOME file."""
    def run(argv, **kwargs):
        home = Path(kwargs["env"]["HOME"])
        if home == Path.home():
            email = read_native()["id_token_email"]
        else:
            email = json.loads((home / agy._RELATIVE_AUTH).read_text())["id_token_email"]
        document = quota()
        for group in document["command"]["data"]["groups"]:
            for bucket in group["buckets"]:
                if group["name"] == "Gemini Models":
                    bucket["remaining_fraction"] = remaining[email]
                else:  # never used: full quota with the 1970 placeholder reset
                    bucket.update(remaining_fraction=1, reset_time="1970-01-01T00:00:00Z")
        return SimpleNamespace(returncode=0, stdout=json.dumps(document), stderr="")
    return run


def test_autoswitch_moves_the_shared_login_through_custody(provider, monkeypatch):
    from ccswap.agy_autoswitch import AgyAutoSwitchEngine
    from ccswap.autoswitch import TickOutcome
    from ccswap.settings import AutoSwitchSettings

    two_accounts(provider)  # account 2 is the native login
    monkeypatch.setattr(agy.spawn, "run", _quota_by_account(
        provider, {"one@example.com": 0.8, "two@example.com": 0.05}))
    events = []
    engine = AgyAutoSwitchEngine(provider, AutoSwitchSettings(strategy="consume-first"), events.append)

    assert engine.tick() is TickOutcome.SWITCHED
    assert read_native()["id_token_email"] == "one@example.com"
    assert provider.status(json_output=True)["activeAccountNumber"] == 1
    assert events[-1].from_ref["number"] == 2
    assert events[-1].warnings == [agy.SWITCH_NOTE]
    rendered = json.dumps([event.to_json() for event in events])
    assert "synthetic-access" not in rendered and "synthetic-refresh" not in rendered


def test_autoswitch_never_targets_an_account_with_pending_recovery(provider, monkeypatch):
    from ccswap.agy_autoswitch import AgyAutoSwitchEngine
    from ccswap.autoswitch import TickOutcome
    from ccswap.settings import AutoSwitchSettings

    induce_recovery(provider, monkeypatch)  # account 1 now needs recovery; 2 is active
    cache_path = provider.backup_dir / "usage-2.json"
    provider._write(cache_path, dict(json.loads(cache_path.read_text()), attemptedAt=0))
    monkeypatch.setattr(agy.spawn, "run", _quota_by_account(
        provider, {"one@example.com": 0.8, "two@example.com": 0}))
    events = []
    engine = AgyAutoSwitchEngine(provider, AutoSwitchSettings(), events.append)

    assert engine.tick() is TickOutcome.BLOCKED
    assert events[-1].reason == "no-candidates"
    assert read_native()["id_token_email"] == "two@example.com"


def test_active_usage_without_rotation_never_writes_native(provider, monkeypatch):
    native(auth())
    provider.add_account()
    writes = []
    real_set = agy.macos_keychain.set_password
    monkeypatch.setattr(agy.macos_keychain, "set_password", lambda *a, **kw: (writes.append(a), real_set(*a, **kw)))
    seen_homes = []

    def run(argv, **kwargs):
        env = kwargs["env"]
        assert env["HOME"] != str(Path.home())
        assert env["USERPROFILE"] == env["HOME"]
        assert env["SSH_TTY"] == "/dev/ccswap-usage"
        assert "SSH_CLIENT" not in env and "SSH_CONNECTION" not in env
        assert kwargs["stdin"] == subprocess.DEVNULL
        seen_homes.append(Path(env["HOME"]))
        return SimpleNamespace(returncode=0, stdout=json.dumps(quota()))

    monkeypatch.setattr(agy.spawn, "run", run)
    account = provider.accounts_snapshot(fetch={"1"}).accounts[0]
    assert account.usage.last_good is not None
    assert account.usage.recovery is None
    assert writes == []
    assert len(seen_homes) == 1 and not seen_homes[0].exists()


def test_active_usage_rotation_on_ssh_file_backend(provider, monkeypatch):
    monkeypatch.setenv("SSH_TTY", "/dev/pts/0")
    monkeypatch.setenv("SSH_CLIENT", "10.0.0.1 54321 22")
    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.1 54321 10.0.0.2 22")
    native_file = Path.home() / agy._RELATIVE_AUTH
    provider._write(native_file, auth())
    provider.add_account()
    refreshed = auth()
    refreshed["token"]["refresh_token"] = "synthetic-ssh-rotated"

    def run(argv, **kwargs):
        env = kwargs["env"]
        assert env["HOME"] != str(Path.home())
        assert env["SSH_TTY"] == "/dev/ccswap-usage"
        assert "SSH_CLIENT" not in env and "SSH_CONNECTION" not in env
        provider._write(Path(env["HOME"]) / agy._RELATIVE_AUTH, refreshed)
        return SimpleNamespace(returncode=0, stdout=json.dumps(quota()))

    monkeypatch.setattr(agy.spawn, "run", run)
    account = provider.accounts_snapshot(fetch={"1"}).accounts[0]
    assert account.usage.recovery is None
    assert json.loads(native_file.read_text()) == refreshed
    assert json.loads(provider._credential_path("1").read_text()) == refreshed


@pytest.mark.parametrize("external", ["switch", "logout"])
def test_active_usage_rotation_with_external_switch_or_logout(provider, monkeypatch, external):
    two_accounts(provider)
    native(auth())  # account 1 active
    refreshed = auth()
    refreshed["token"]["refresh_token"] = "synthetic-rotated-during-switch"

    def run(argv, **kwargs):
        provider._write(Path(kwargs["env"]["HOME"]) / agy._RELATIVE_AUTH, refreshed)
        if external == "switch":
            native(auth("two@example.com"))
        else:
            agy.macos_keychain.delete_password(agy._SERVICE, agy._ACCOUNT)
        return SimpleNamespace(returncode=0, stdout=json.dumps(quota()))

    monkeypatch.setattr(agy.spawn, "run", run)
    account = provider.accounts_snapshot(fetch={"1"}).accounts[0]
    assert account.usage.recovery is None and account.switchable is True
    assert json.loads(provider._credential_path("1").read_text()) == refreshed
    if external == "switch":
        assert read_native()["id_token_email"] == "two@example.com"
    else:
        assert agy.macos_keychain.get_password(agy._SERVICE, agy._ACCOUNT) is None


def test_active_usage_rotation_with_external_same_account_conflict(provider, monkeypatch):
    native(auth())
    provider.add_account()
    external = auth()
    external["token"]["refresh_token"] = "synthetic-external-rotated"
    refreshed = auth()
    refreshed["token"]["refresh_token"] = "synthetic-poll-rotated"

    def run(argv, **kwargs):
        native(external)
        provider._write(Path(kwargs["env"]["HOME"]) / agy._RELATIVE_AUTH, refreshed)
        return SimpleNamespace(returncode=0, stdout=json.dumps(quota()))

    monkeypatch.setattr(agy.spawn, "run", run)
    account = provider.accounts_snapshot(fetch={"1"}).accounts[0]
    assert account.switchable is False
    assert account.usage.recovery is not None
    assert account.usage.recovery.kind == "refresh-conflict"
    assert read_native() == external
    assert json.loads(provider._credential_path("1").read_text()) == auth()
    assert json.loads(Path(account.usage.recovery.path).read_text()) == refreshed


def test_active_usage_concurrent_access_token_refresh_adopts_native(provider, monkeypatch):
    native(auth())
    provider.add_account()
    external = auth()
    external["token"]["access_token"] = "synthetic-live-access"
    external["token"]["expiry"] = "2026-12-01T01:00:00Z"
    poll_access = auth()
    poll_access["token"]["access_token"] = "synthetic-poll-access"
    poll_access["token"]["expiry"] = "2026-12-01T01:01:00Z"

    def run(argv, **kwargs):
        native(external)
        provider._write(Path(kwargs["env"]["HOME"]) / agy._RELATIVE_AUTH, poll_access)
        return SimpleNamespace(returncode=0, stdout=json.dumps(quota()))

    monkeypatch.setattr(agy.spawn, "run", run)
    account = provider.accounts_snapshot(fetch={"1"}).accounts[0]
    assert account.usage.recovery is None and account.switchable is True
    assert read_native() == external
    assert json.loads(provider._credential_path("1").read_text()) == external


def test_active_usage_rotation_wins_over_live_access_token_refresh(provider, monkeypatch):
    native(auth())
    provider.add_account()
    live_access = auth()
    live_access["token"]["access_token"] = "synthetic-live-access"
    live_access["token"]["expiry"] = "2026-12-01T01:00:00Z"
    rotated = auth()
    rotated["token"]["refresh_token"] = "synthetic-poll-rotated"

    def run(argv, **kwargs):
        native(live_access)
        provider._write(Path(kwargs["env"]["HOME"]) / agy._RELATIVE_AUTH, rotated)
        return SimpleNamespace(returncode=0, stdout=json.dumps(quota()))

    monkeypatch.setattr(agy.spawn, "run", run)
    account = provider.accounts_snapshot(fetch={"1"}).accounts[0]
    assert account.usage.recovery is None and account.switchable is True
    assert read_native() == rotated
    assert json.loads(provider._credential_path("1").read_text()) == rotated
    assert not list(provider.backup_dir.glob("refresh-conflict-1-*.json"))


def test_active_usage_rotation_persists_even_on_nonzero_exit(provider, monkeypatch):
    native(auth())
    provider.add_account()
    refreshed = auth()
    refreshed["token"]["refresh_token"] = "synthetic-rotated-before-fail"

    def run(argv, **kwargs):
        provider._write(Path(kwargs["env"]["HOME"]) / agy._RELATIVE_AUTH, refreshed)
        return SimpleNamespace(returncode=1, stdout="", stderr="transient failure")

    monkeypatch.setattr(agy.spawn, "run", run)
    account = provider.accounts_snapshot(fetch={"1"}).accounts[0]
    assert account.usage.recovery is None
    assert account.usage.last_error == "Antigravity usage command failed"
    assert read_native() == refreshed
    assert json.loads(provider._credential_path("1").read_text()) == refreshed


def test_active_usage_identity_mismatch_never_touches_native(provider, monkeypatch):
    native(auth())
    provider.add_account()
    wrong = auth("two@example.com")

    def run(argv, **kwargs):
        provider._write(Path(kwargs["env"]["HOME"]) / agy._RELATIVE_AUTH, wrong)
        return SimpleNamespace(returncode=0, stdout=json.dumps(quota()))

    monkeypatch.setattr(agy.spawn, "run", run)
    account = provider.accounts_snapshot(fetch={"1"}).accounts[0]
    assert account.usage.recovery is not None
    assert account.usage.recovery.kind == "refresh-persistence"
    assert read_native() == auth()
    assert json.loads(provider._credential_path("1").read_text()) == auth()


@pytest.mark.parametrize("reason", ["timeout", "oversized"])
def test_active_usage_writeback_failure_recovers_without_rollback(provider, monkeypatch, reason):
    native(auth())
    provider.add_account()
    refreshed = auth()
    refreshed["token"]["refresh_token"] = (
        "x" * 2500 if reason == "oversized" else "synthetic-writeback-timeout"
    )
    real_set = agy.macos_keychain.set_password
    child_files = []

    def run(argv, **kwargs):
        child_file = Path(kwargs["env"]["HOME"]) / agy._RELATIVE_AUTH
        child_files.append(child_file)
        provider._write(child_file, refreshed)
        if reason == "timeout":
            monkeypatch.setattr(
                agy.macos_keychain,
                "set_password",
                lambda *a, **kw: (_ for _ in ()).throw(agy.macos_keychain.KeychainTimeout("timeout")),
            )
        return SimpleNamespace(returncode=0, stdout=json.dumps(quota()))

    monkeypatch.setattr(agy.spawn, "run", run)
    account = provider.accounts_snapshot(fetch={"1"}).accounts[0]
    assert account.switchable is False
    assert account.usage.recovery is not None
    assert account.usage.recovery.kind == "refresh-persistence"
    assert Path(account.usage.recovery.path) == child_files[0]
    assert read_native() == auth()
    assert json.loads(provider._credential_path("1").read_text()) == auth()
    assert json.loads(child_files[0].read_text()) == refreshed

    # Before 90s elapses, another snapshot must neither clobber nor discard the retained token.
    early = provider.accounts_snapshot(fetch=set()).accounts[0]
    assert early.usage.recovery is not None
    assert json.loads(child_files[0].read_text()) == refreshed

    if reason == "timeout":
        # Once Keychain recovers and the 90s orphan window passes, both stores heal without rollback.
        monkeypatch.setattr(agy.macos_keychain, "set_password", real_set)
        later = time.time_ns() + 10**12
        monkeypatch.setattr(agy.time, "time_ns", lambda: later)
        healed = agy.AgyAccountSwitcher().accounts_snapshot(fetch=set()).accounts[0]
        assert healed.usage.recovery is None and healed.switchable is True
        assert read_native() == refreshed
        assert json.loads(provider._credential_path("1").read_text()) == refreshed
        assert not child_files[0].exists()
        # A subsequent snapshot still keeps the healed credentials.
        again = agy.AgyAccountSwitcher().accounts_snapshot(fetch=set()).accounts[0]
        assert again.usage.recovery is None
        assert read_native() == refreshed
        assert json.loads(provider._credential_path("1").read_text()) == refreshed


def test_active_writeback_failure_shows_retry_not_relogin(provider, monkeypatch, capsys):
    """While a failed active writeback waits to self-heal, list, card and menu
    say it is retrying, and the bare re-login text never leads."""
    from ccswap import menubar_controller
    from tests.test_tui import card, mini

    native(auth())
    provider.add_account()
    provider.accounts_snapshot(fetch={"1"})  # seed lastGood
    cache_path = provider.backup_dir / "usage-1.json"
    provider._write(cache_path, dict(json.loads(cache_path.read_text()), attemptedAt=0))
    refreshed = auth()
    refreshed["token"]["refresh_token"] = "synthetic-writeback-retry"
    real_set = agy.macos_keychain.set_password

    def run(argv, **kwargs):
        provider._write(Path(kwargs["env"]["HOME"]) / agy._RELATIVE_AUTH, refreshed)
        monkeypatch.setattr(
            agy.macos_keychain, "set_password",
            lambda *a, **kw: (_ for _ in ()).throw(agy.macos_keychain.KeychainTimeout("timeout")),
        )
        return SimpleNamespace(returncode=0, stdout=json.dumps(quota()))

    monkeypatch.setattr(agy.spawn, "run", run)
    account = provider.accounts_snapshot(fetch={"1"}).accounts[0]
    assert account.usage.recovery.kind == "refresh-persistence"
    monkeypatch.setattr(agy.spawn, "run", lambda *args, **kwargs: pytest.fail("pending recovery refetched"))

    capsys.readouterr()
    provider.list_accounts()
    listed = capsys.readouterr().out
    assert "ccswap retries it in a few minutes" in listed
    assert "Recovery required" not in listed
    assert listed.index("retries it") < listed.index("ccswap agy add")
    for text in (card(account, 100, provider="agy").plain, mini(account, 0, provider="agy").plain):
        assert "ccswap retries it in a few minutes" in text
        assert "Recovery required" not in text
        assert account.usage.recovery.path in text
    row = menubar_controller._account_row(account, time.time(), "Antigravity")
    assert row["note"] == "Saving refreshed login, retrying"

    # After the retry window with Keychain back, the next snapshot clears every message.
    monkeypatch.setattr(agy.macos_keychain, "set_password", real_set)
    monkeypatch.setattr(agy.spawn, "run",
                        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout=json.dumps(quota())))
    later = time.time_ns() + 10**12
    monkeypatch.setattr(agy.time, "time_ns", lambda: later)
    capsys.readouterr()
    agy.AgyAccountSwitcher().list_accounts()
    healed = capsys.readouterr().out
    assert "retries it" not in healed and "ccswap agy add" not in healed


@pytest.mark.parametrize("mode", ["exit", "oauth-prompt"])
def test_active_usage_auth_failure_preserves_cache_without_recovery(provider, monkeypatch, mode):
    native(auth())
    provider.add_account()
    provider.accounts_snapshot(fetch={"1"})  # seed lastGood
    cache_path = provider.backup_dir / "usage-1.json"
    provider._write(cache_path, dict(json.loads(cache_path.read_text()), attemptedAt=0))
    seen_homes = []

    def run(argv, **kwargs):
        seen_homes.append(Path(kwargs["env"]["HOME"]))
        if mode == "exit":
            return SimpleNamespace(returncode=1, stdout="", stderr="Open https://accounts.google.com/secret")
        return SimpleNamespace(returncode=0, stdout="Open the following URL in your local browser", stderr="")

    monkeypatch.setattr(agy.spawn, "run", run)
    account = provider.accounts_snapshot(fetch={"1"}).accounts[0]
    assert account.usage.recovery is None
    assert account.usage.last_good is not None
    assert account.usage.last_error in agy._USAGE_ERRORS
    assert "accounts.google.com" not in (account.usage.last_error or "")
    assert len(seen_homes) == 1 and not seen_homes[0].exists()


def test_direct_invoke_usage_active_resolves_pre_spawn_native(provider, monkeypatch):
    two_accounts(provider)  # account 2 is active in Keychain
    refreshed = auth()
    refreshed["token"]["refresh_token"] = "synthetic-direct-rotated"

    def run(argv, **kwargs):
        provider._write(Path(kwargs["env"]["HOME"]) / agy._RELATIVE_AUTH, refreshed)
        return SimpleNamespace(returncode=0, stdout=json.dumps(quota()))

    monkeypatch.setattr(agy.spawn, "run", run)
    result = provider._invoke_usage("1", agy.Credential.parse(auth()), True)
    assert "scoped" in result
    assert json.loads(provider._credential_path("1").read_text()) == refreshed
    # Account 2 in Keychain was never overwritten by a stale active=True direct call for account 1.
    assert read_native()["id_token_email"] == "two@example.com"


def test_reconcile_interrupted_active_external_fork_and_retry(provider, monkeypatch):
    native(auth())
    provider.add_account()
    rotated = auth()
    rotated["token"]["refresh_token"] = "synthetic-interrupted-rotated"
    home = interrupted_fetch(provider, rotated)

    # 1. External durable same-account fork: refuse to auto-heal.
    external = auth()
    external["token"]["refresh_token"] = "synthetic-external-fork"
    native(external)
    blocked(provider, monkeypatch)
    assert read_native() == external
    assert json.loads(provider._credential_path("1").read_text()) == auth()
    assert home.exists()

    # 2. Native still at pre-rotation baseline, but Keychain write fails during heal: keep marker for retry.
    native(auth())
    real_set = agy.macos_keychain.set_password
    monkeypatch.setattr(
        agy.macos_keychain,
        "set_password",
        lambda *a, **kw: (_ for _ in ()).throw(agy.macos_keychain.KeychainTimeout("timeout")),
    )
    blocked(provider, monkeypatch)
    assert read_native() == auth()
    assert json.loads(provider._credential_path("1").read_text()) == auth()
    assert home.exists()

    # 3. Once Keychain recovers, heal both native and saved without same-pass rollback.
    monkeypatch.setattr(agy.macos_keychain, "set_password", real_set)
    healed = agy.AgyAccountSwitcher().accounts_snapshot(fetch=set()).accounts[0]
    assert healed.usage.recovery is None and healed.switchable is True
    assert read_native() == rotated
    assert json.loads(provider._credential_path("1").read_text()) == rotated
    assert not home.exists()


def test_reconcile_interrupted_active_ephemeral_access_adopts_native(provider, monkeypatch):
    native(auth())
    provider.add_account()
    interrupted_access = auth()
    interrupted_access["token"]["access_token"] = "synthetic-interrupted-access"
    interrupted_access["token"]["expiry"] = "2026-12-01T01:00:00Z"
    home = interrupted_fetch(provider, interrupted_access)

    live_access = auth()
    live_access["token"]["access_token"] = "synthetic-live-access"
    live_access["token"]["expiry"] = "2026-12-01T02:00:00Z"
    native(live_access)

    healed = agy.AgyAccountSwitcher().accounts_snapshot(fetch=set()).accounts[0]
    assert healed.usage.recovery is None and healed.switchable is True
    assert read_native() == live_access
    assert json.loads(provider._credential_path("1").read_text()) == live_access
    assert not home.exists()


def test_reconcile_interrupted_active_rotation_wins_over_live_access_refresh(provider, monkeypatch):
    native(auth())
    provider.add_account()
    rotated = auth()
    rotated["token"]["refresh_token"] = "synthetic-interrupted-rotated"
    home = interrupted_fetch(provider, rotated)

    live_access = auth()
    live_access["token"]["access_token"] = "synthetic-live-access"
    live_access["token"]["expiry"] = "2026-12-01T02:00:00Z"
    native(live_access)

    healed = agy.AgyAccountSwitcher().accounts_snapshot(fetch=set()).accounts[0]
    assert healed.usage.recovery is None and healed.switchable is True
    assert read_native() == rotated
    assert json.loads(provider._credential_path("1").read_text()) == rotated
    assert not home.exists()


def test_switch_away_with_unchanged_login_does_not_block_active_auto_heal(provider, monkeypatch):
    two_accounts(provider)
    native(auth())  # account 1 active
    refreshed = auth()
    refreshed["token"]["refresh_token"] = "synthetic-rotated-before-switch"
    real_set = agy.macos_keychain.set_password
    child_files = []

    def run(argv, **kwargs):
        child_file = Path(kwargs["env"]["HOME"]) / agy._RELATIVE_AUTH
        child_files.append(child_file)
        provider._write(child_file, refreshed)
        monkeypatch.setattr(
            agy.macos_keychain,
            "set_password",
            lambda *a, **kw: (_ for _ in ()).throw(agy.macos_keychain.KeychainTimeout("timeout")),
        )
        return SimpleNamespace(returncode=0, stdout=json.dumps(quota()))

    monkeypatch.setattr(agy.spawn, "run", run)
    first = provider.accounts_snapshot(fetch={"1"}).accounts[0]
    assert first.usage.recovery is not None
    # Keychain recovers and autoswitch moves from account 1 (unchanged native) to account 2.
    monkeypatch.setattr(agy.macos_keychain, "set_password", real_set)
    provider.switch_to("2", json_output=True)
    assert read_native()["id_token_email"] == "two@example.com"

    # After 90s, account 1 (now inactive) auto-heals its saved copy without touching active account 2.
    later = time.time_ns() + 10**12
    monkeypatch.setattr(agy.time, "time_ns", lambda: later)
    healed = agy.AgyAccountSwitcher().accounts_snapshot(fetch=set()).accounts[0]
    assert healed.usage.recovery is None and healed.switchable is True
    assert json.loads(provider._credential_path("1").read_text()) == refreshed
    assert read_native()["id_token_email"] == "two@example.com"
    assert not child_files[0].exists()


def test_standby_round_trips_through_cli_list_and_json(provider, capsys):
    two_accounts(provider)
    spec = providers.get("agy")
    cli._provider_command(spec, ["standby", "2"])
    assert "on standby" in capsys.readouterr().out
    cli._provider_command(spec, ["standby"])
    assert "two@example.com" in capsys.readouterr().out
    assert provider.standby_accounts() == [("2", "two@example.com")]

    cli._provider_command(spec, ["list", "--json"])
    rows = json.loads(capsys.readouterr().out)["accounts"]
    assert [row["standby"] for row in rows] == [False, True]
    provider.list_accounts()
    assert capsys.readouterr().out.count("(standby)") == 1
    assert provider.status(json_output=True)["standby"] is True  # account 2 is the native login
    provider.status()
    assert "(standby)" in capsys.readouterr().out

    cli._provider_command(spec, ["standby", "2", "--unset"])
    assert "regular account again" in capsys.readouterr().out
    assert provider.standby_accounts() == []
    cli._provider_command(spec, ["list", "--json"])
    assert [row["standby"] for row in json.loads(capsys.readouterr().out)["accounts"]] == [False, False]


def test_standby_survives_the_capture_every_switch_performs(provider):
    two_accounts(provider)
    provider.set_account_standby("1", True)
    provider.switch_to("2", json_output=True)  # captures account 1's login again
    provider.switch_to("1", json_output=True)
    assert provider.standby_accounts() == [("1", "one@example.com")]


def test_standby_unset_requires_an_account():
    with pytest.raises(SystemExit):
        cli._provider_command(providers.get("agy"), ["standby", "--unset"])


def _parsed_usage(remaining: float) -> dict:
    payload = quota()
    for group in payload["command"]["data"]["groups"]:
        for bucket in group["buckets"]:
            bucket["remaining_fraction"] = remaining
    return agy.parse_usage(payload)


def test_agy_auto_pick_respects_threshold_standby_and_leases(provider):
    two_accounts(provider)
    # Seed cached usage: account 1 is at 95% used (remaining 0.05), account 2 is at 20% used (remaining 0.80).
    provider._write(
        provider.backup_dir / "usage-1.json",
        {
            "lastGood": _parsed_usage(0.05),
            "fetchedAt": time.time(),
            "attemptedAt": time.time(),
            "error": None,
            "recovery": None,
        },
    )
    provider._write(
        provider.backup_dir / "usage-2.json",
        {
            "lastGood": _parsed_usage(0.80),
            "fetchedAt": time.time(),
            "attemptedAt": time.time(),
            "error": None,
            "recovery": None,
        },
    )
    picked = provider.auto_pick_account(threshold=90.0, reserve_5h=0.0, reserve_7d=0.0, record_lease=True)
    assert picked is not None
    assert picked[0] == "2"

    # When both are over threshold, auto_pick_account returns None.
    provider._write(
        provider.backup_dir / "usage-2.json",
        {
            "lastGood": _parsed_usage(0.08),
            "fetchedAt": time.time(),
            "attemptedAt": time.time(),
            "error": None,
            "recovery": None,
        },
    )
    assert provider.auto_pick_account(threshold=90.0, reserve_5h=0.0, reserve_7d=0.0) is None


def test_agy_auto_pick_first_pick_stays_under_hard_ceiling(provider):
    two_accounts(provider)
    for n in ("1", "2"):
        provider._write(
            provider.backup_dir / f"usage-{n}.json",
            {
                "lastGood": _parsed_usage(0.15),
                "fetchedAt": time.time(),
                "attemptedAt": time.time(),
                "error": None,
                "recovery": None,
            },
        )
    # Both at 85%: under the 90% threshold, but over an 80% guard ceiling.
    assert provider.auto_pick_account(threshold=90.0, reserve_5h=0.0, reserve_7d=0.0) is not None
    assert provider.auto_pick_account(
        threshold=90.0, reserve_5h=0.0, reserve_7d=0.0, hard_ceiling=80.0
    ) is None
    assert provider.auto_pick_account(
        threshold=90.0, reserve_5h=0.0, reserve_7d=0.0, hard_ceiling=80.0, gates={"weekly": 95.0}
    ) is None


def test_agy_auto_pick_ceiling_tier_keeps_stricter_window_gates(provider):
    two_accounts(provider)
    for n in ("1", "2"):
        provider._write(
            provider.backup_dir / f"usage-{n}.json",
            {"lastGood": _parsed_usage(0.05), "fetchedAt": time.time(),
             "attemptedAt": time.time(), "error": None, "recovery": None},
        )
    # Both at 95%: over the 90% threshold, under the 98% ceiling.
    assert provider.auto_pick_account(
        threshold=90.0, reserve_5h=0.0, reserve_7d=0.0, hard_ceiling=98.0
    ) is not None
    # A weekly gate of 70 (stricter than the threshold) still holds in the ceiling tier.
    assert provider.auto_pick_account(
        threshold=90.0, reserve_5h=0.0, reserve_7d=0.0, hard_ceiling=98.0, gates={"weekly": 70.0}
    ) is None
    # A looser gate is lifted to the ceiling like the default.
    assert provider.auto_pick_account(
        threshold=90.0, reserve_5h=0.0, reserve_7d=0.0, hard_ceiling=98.0, gates={"weekly": 95.0}
    ) is not None


def test_agy_auto_pick_does_not_rank_an_old_reading(provider):
    two_accounts(provider)
    old = time.time() - 3600
    # Account 1's reading is an hour old and looks nearly unused; account 2 is
    # fresh at 50% used. The old low value must not win the pick.
    provider._write(
        provider.backup_dir / "usage-1.json",
        {"lastGood": _parsed_usage(0.95), "fetchedAt": old, "attemptedAt": old,
         "error": None, "recovery": None},
    )
    provider._write(
        provider.backup_dir / "usage-2.json",
        {"lastGood": _parsed_usage(0.50), "fetchedAt": time.time(), "attemptedAt": time.time(),
         "error": None, "recovery": None},
    )
    picked = provider.auto_pick_account(threshold=90.0, reserve_5h=0.0, reserve_7d=0.0, record_lease=False)
    assert picked is not None
    assert picked[0] == "2"


def test_agy_auto_pick_old_exhausted_reading_still_rejects(provider):
    two_accounts(provider)
    old = time.time() - 3600
    # An old reading over the threshold with unexpired windows still drops the
    # account: quota only grows until the reset.
    for number in ("1", "2"):
        provider._write(
            provider.backup_dir / f"usage-{number}.json",
            {"lastGood": _parsed_usage(0.05), "fetchedAt": old, "attemptedAt": old,
             "error": None, "recovery": None},
        )
    assert provider.auto_pick_account(threshold=90.0, reserve_5h=0.0, reserve_7d=0.0, record_lease=False) is None


def _seed_weekly(provider, number: str, weekly_pct: float, weekly_reset: float,
                 five_hour_pct: float = 5.0) -> None:
    from datetime import datetime, timezone

    def iso(ts: float) -> str:
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    now = time.time()
    provider._write(
        provider.backup_dir / f"usage-{number}.json",
        {
            "lastGood": {"scoped": [
                {"group": "Gemini Models", "window": "weekly", "pct": weekly_pct,
                 "name": "Gemini Models · weekly", "bucket_id": "gemini-weekly",
                 "bucket_name": "Weekly Limit Remaining", "resets_at": iso(weekly_reset)},
                {"group": "Gemini Models", "window": "5h", "pct": five_hour_pct,
                 "name": "Gemini Models · 5h", "bucket_id": "gemini-5h",
                 "bucket_name": "Five Hour Limit Remaining", "resets_at": iso(now + 3 * 3600)},
            ]},
            "fetchedAt": now, "attemptedAt": now, "error": None, "recovery": None,
        },
    )


def test_agy_auto_pick_consume_first_drains_the_most_used_account(provider):
    two_accounts(provider)
    # Weekly resets four minutes apart: the same hour, so a tie on reset.
    base = (time.time() // 3600 + 100) * 3600
    _seed_weekly(provider, "1", 35.0, base + 240)
    _seed_weekly(provider, "2", 32.0, base)
    best = provider.auto_pick_account(threshold=90.0, record_lease=False)
    assert best is not None and best[0] == "2"  # default spreads to the least used
    drain = provider.auto_pick_account(threshold=90.0, record_lease=False, strategy="consume-first")
    assert drain is not None and drain[0] == "1"


def test_agy_auto_pick_waits_for_poll_before_using_ceiling(provider, monkeypatch):
    from threading import Event

    two_accounts(provider)
    _seed_weekly(provider, "1", 93.0, time.time() + 86400)
    polling, observed = Event(), Event()
    read = provider.read_cached_accounts
    usage = agy.spawn.run

    def poll(argv, **kwargs):
        polling.set()
        assert observed.wait(5)
        return usage(argv, **kwargs)

    def read_during_poll():
        data, caches = read()
        if caches["2"]["recovery"]:
            observed.set()
        return data, caches

    monkeypatch.setattr(agy.spawn, "run", poll)
    monkeypatch.setattr(provider, "read_cached_accounts", read_during_poll)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        refresh = pool.submit(provider.accounts_snapshot, fetch={"2"})
        assert polling.wait(5)
        picked = provider.auto_pick_account(threshold=90, hard_ceiling=98, strategy="consume-first")
        refresh.result(timeout=5)
    assert picked is not None and picked[0] == "2"


def test_agy_auto_pick_still_excludes_unresolved_refresh(provider, tmp_path):
    two_accounts(provider)
    reset = time.time() + 86400
    _seed_weekly(provider, "1", 93.0, reset)
    _seed_weekly(provider, "2", 53.0, reset)
    cache = provider._usage_cache("2")
    cache["recovery"] = {"kind": "refresh-persistence", "path": str(tmp_path / "pending")}
    provider._write(provider.backup_dir / "usage-2.json", cache)

    assert provider.auto_pick_account(threshold=90, strategy="consume-first") is None
    assert provider._usage_cache("2")["recovery"] == cache["recovery"]


def test_agy_auto_pick_consume_first_prefers_soonest_weekly_reset(provider):
    two_accounts(provider)
    base = (time.time() // 3600 + 10) * 3600
    _seed_weekly(provider, "1", 60.0, base + 3 * 86400)
    _seed_weekly(provider, "2", 10.0, base)
    picked = provider.auto_pick_account(threshold=90.0, record_lease=False, strategy="consume-first")
    assert picked is not None and picked[0] == "2"


def test_agy_auto_pick_consume_first_keeps_bursts_on_one_account(provider):
    two_accounts(provider)
    base = (time.time() // 3600 + 100) * 3600
    _seed_weekly(provider, "1", 50.0, base)
    _seed_weekly(provider, "2", 20.0, base)
    picks = [
        provider.auto_pick_account(threshold=90.0, record_lease=True, strategy="consume-first")
        for _ in range(3)
    ]
    assert [p[0] for p in picks] == ["1", "1", "1"]
    assert [p[2] for p in picks] == [0, 1, 2]  # leases still counted


def test_agy_auto_pick_consume_first_moves_on_at_the_threshold(provider):
    two_accounts(provider)
    base = (time.time() // 3600 + 100) * 3600
    _seed_weekly(provider, "1", 91.0, base)
    _seed_weekly(provider, "2", 20.0, base)
    picked = provider.auto_pick_account(threshold=90.0, record_lease=False, strategy="consume-first")
    assert picked is not None and picked[0] == "2"
    # A 5h window at its gate also moves the pick, even on the more-used account.
    _seed_weekly(provider, "1", 50.0, base, five_hour_pct=95.0)
    picked = provider.auto_pick_account(threshold=90.0, record_lease=False, strategy="consume-first")
    assert picked is not None and picked[0] == "2"


def test_agy_stage_session_dir_isolates_token_and_symlinks_t3_state(provider, tmp_path):
    two_accounts(provider)
    profile = tmp_path / "t3-profile"
    acp_dir = profile / "antigravity-acp"
    (acp_dir / "conversations").mkdir(parents=True)
    (acp_dir / "conversations" / "conv1.pb").write_text("history")
    (acp_dir / "settings.json").write_text('{"ok": true}')
    cfg_dir = profile / "config"
    (cfg_dir / "skills").mkdir(parents=True)
    (cfg_dir / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"agent-tincan": {"command": "/bin/tincan", "args": ["mcp"]}}})
    )
    (cfg_dir / "skills.json").write_text('{"entries": []}')
    (cfg_dir / "GEMINI.md").write_text("# global instructions\n")

    stage, rewritten, env_updates = provider.stage_session_dir(
        "2",
        ["acp", "--gemini-dir", str(profile), "--app-data-dir", "antigravity-acp"],
    )
    expected_tag = hashlib.sha256(str(profile.resolve()).encode("utf-8")).hexdigest()[:12]
    assert stage.name == f"2-two_example.com-{expected_tag}"
    assert rewritten == ["acp", "--gemini-dir", str(stage), "--app-data-dir", "antigravity-acp"]
    assert env_updates["GEMINI_HOME"] == str(stage)
    assert env_updates["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] == "1"

    staged_token = stage / "antigravity-acp" / "antigravity-oauth-token"
    assert staged_token.is_file() and not staged_token.is_symlink()
    assert json.loads(staged_token.read_text())["id_token_email"] == "two@example.com"
    if os.name != "nt":
        assert (staged_token.stat().st_mode & 0o777) == 0o600

    assert (stage / "antigravity-acp" / "conversations").is_symlink()
    assert (stage / "antigravity-acp" / "conversations" / "conv1.pb").read_text() == "history"
    assert (stage / "antigravity-acp" / "settings.json").is_symlink()

    staged_cfg = stage / "config"
    assert staged_cfg.is_symlink()
    assert staged_cfg.resolve() == cfg_dir.resolve()
    assert "agent-tincan" in json.loads((staged_cfg / "mcp_config.json").read_text())["mcpServers"]
    assert (staged_cfg / "GEMINI.md").read_text() == "# global instructions\n"


def test_agy_stage_session_dir_shares_files_created_after_staging(provider, tmp_path):
    """A fresh profile has no settings yet; whatever agy writes later must land
    in the shared profile, and a private copy from an older stage is adopted."""
    two_accounts(provider)
    profile = tmp_path / "t3-profile"
    args = ["acp", "--gemini-dir", str(profile), "--app-data-dir", "antigravity-acp"]
    src_app = profile / "antigravity-acp"

    stage, _, _ = provider.stage_session_dir("2", args)
    dst_app = stage / "antigravity-acp"
    (dst_app / "settings.json").write_text('{"theme": "dark"}')
    assert (src_app / "settings.json").read_text() == '{"theme": "dark"}'
    (dst_app / "mcp" / "server.json").write_text("{}")
    assert (src_app / "mcp" / "server.json").is_file()

    other, _, _ = provider.stage_session_dir("1", args)
    assert (other / "antigravity-acp" / "settings.json").read_text() == '{"theme": "dark"}'

    # Older stage holding a private installation_id: adopted into the profile.
    (dst_app / "installation_id").unlink()
    (dst_app / "installation_id").write_text("abc")
    provider.stage_session_dir("2", args)
    assert (dst_app / "installation_id").is_symlink()
    assert (src_app / "installation_id").read_text() == "abc"


@pytest.mark.parametrize("form", ["split", "equals"])
@pytest.mark.parametrize("bad", ["ABS", "../escape", "nested/../../escape", ".", ""])
def test_agy_stage_session_dir_rejects_app_data_dir_outside_stage(provider, tmp_path, form, bad):
    two_accounts(provider)
    profile = tmp_path / "t3-profile"
    shared_acp = profile / "antigravity-acp"
    shared_acp.mkdir(parents=True)
    value = str(shared_acp) if bad == "ABS" else bad
    app_args = ["--app-data-dir", value] if form == "split" else [f"--app-data-dir={value}"]

    with pytest.raises(agy.AgyError, match="--app-data-dir"):
        provider.stage_session_dir("2", ["acp", "--gemini-dir", str(profile), *app_args])

    assert not (shared_acp / "antigravity-oauth-token").exists()
    assert not (tmp_path / "escape").exists()


def test_agy_stage_session_dir_links_a_relative_gemini_dir_by_absolute_path(provider, tmp_path, monkeypatch):
    two_accounts(provider)
    profile = tmp_path / "t3-profile"
    (profile / "antigravity-acp" / "conversations").mkdir(parents=True)
    (profile / "antigravity-acp" / "conversations" / "conv1.pb").write_text("history")
    (profile / "config").mkdir()
    (profile / "config" / "GEMINI.md").write_text("# rules\n")
    monkeypatch.chdir(tmp_path)

    stage, _, _ = provider.stage_session_dir(
        "2", ["acp", "--gemini-dir", "./t3-profile", "--app-data-dir", "antigravity-acp"]
    )
    conversations = stage / "antigravity-acp" / "conversations"
    assert os.path.isabs(os.readlink(conversations))
    assert (conversations / "conv1.pb").read_text() == "history"
    assert os.path.isabs(os.readlink(stage / "config"))
    assert (stage / "config" / "GEMINI.md").read_text() == "# rules\n"


def test_agy_stage_session_dir_heals_boilerplate_config_dir(provider, tmp_path):
    two_accounts(provider)
    profile = tmp_path / "t3-profile"
    cfg_dir = profile / "config"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"agent-tincan": {"command": "/bin/tincan"}}})
    )

    tag = hashlib.sha256(str(profile.resolve()).encode("utf-8")).hexdigest()[:12]
    existing_stage = provider.backup_dir / "sessions" / f"1-one_example.com-{tag}"
    stale_cfg = existing_stage / "config"
    (stale_cfg / "projects").mkdir(parents=True)
    (stale_cfg / ".migrated").write_text("")
    (stale_cfg / "mcp_config.json").write_text("")
    (stale_cfg / "config.json").write_text('{"plugins": {"swarm": {"enabled": true}}}')

    stage, _, _ = provider.stage_session_dir(
        "1",
        ["acp", "--gemini-dir", str(profile), "--app-data-dir", "antigravity-acp"],
    )
    assert stage == existing_stage
    assert (stage / "config").is_symlink()
    assert (stage / "config").resolve() == cfg_dir.resolve()
    assert not list(stage.glob("config.ccswap-backup-*"))


def test_agy_stage_session_dir_backs_up_non_boilerplate_config_dir(provider, tmp_path):
    two_accounts(provider)
    profile = tmp_path / "t3-profile"
    cfg_dir = profile / "config"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"agent-tincan": {"command": "/bin/tincan"}}})
    )

    tag = hashlib.sha256(str(profile.resolve()).encode("utf-8")).hexdigest()[:12]
    existing_stage = provider.backup_dir / "sessions" / f"1-one_example.com-{tag}"
    custom_cfg = existing_stage / "config"
    custom_cfg.mkdir(parents=True)
    custom_payload = json.dumps({"mcpServers": {"custom": {"command": "/bin/custom"}}})
    (custom_cfg / "mcp_config.json").write_text(custom_payload)

    stage, _, _ = provider.stage_session_dir(
        "1",
        ["acp", "--gemini-dir", str(profile), "--app-data-dir", "antigravity-acp"],
    )
    assert (stage / "config").is_symlink()
    assert (stage / "config").resolve() == cfg_dir.resolve()
    backups = list(stage.glob("config.ccswap-backup-*"))
    assert len(backups) == 1
    assert (backups[0] / "mcp_config.json").read_text() == custom_payload


def test_agy_stage_session_dir_isolates_multiple_t3_profiles(provider, tmp_path):
    two_accounts(provider)
    profile_a = tmp_path / "profile-a"
    profile_b = tmp_path / "profile-b"
    for p, srv in ((profile_a, "srv-a"), (profile_b, "srv-b")):
        (p / "config").mkdir(parents=True)
        (p / "config" / "mcp_config.json").write_text(
            json.dumps({"mcpServers": {srv: {"command": f"/bin/{srv}"}}})
        )

    stage_a, _, _ = provider.stage_session_dir("1", ["acp", "--gemini-dir", str(profile_a)])
    stage_b, _, _ = provider.stage_session_dir("1", ["acp", "--gemini-dir", str(profile_b)])

    assert stage_a != stage_b
    assert (stage_a / "config").resolve() == (profile_a / "config").resolve()
    assert (stage_b / "config").resolve() == (profile_b / "config").resolve()
    assert "srv-a" in json.loads((stage_a / "config" / "mcp_config.json").read_text())["mcpServers"]
    assert "srv-b" in json.loads((stage_b / "config" / "mcp_config.json").read_text())["mcpServers"]


def test_agy_stage_session_dir_standalone_links_home_gemini_config(provider, tmp_path, monkeypatch):
    two_accounts(provider)
    fake_home = tmp_path / "home"
    home_cfg = fake_home / ".gemini" / "config"
    home_cfg.mkdir(parents=True)
    (home_cfg / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"agent-tincan": {"command": "/bin/tincan"}}})
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    # Pre-seed boilerplate .gemini/config to verify standalone self-heal too.
    existing_stage = provider.backup_dir / "sessions" / "1-one_example.com"
    stale = existing_stage / ".gemini" / "config"
    (stale / "projects").mkdir(parents=True)
    (stale / ".migrated").write_text("")
    (stale / "mcp_config.json").write_text("")
    (stale / "projects" / "default-cli-project.json").write_text(
        json.dumps({"id": "default-cli-project", "name": "CLI Project", "projectResources": {}})
    )

    stage, rewritten, env_updates = provider.stage_session_dir("1", ["chat"])
    assert stage == existing_stage
    assert rewritten == ["chat"]
    assert env_updates["HOME"] == str(stage)
    assert env_updates["GEMINI_HOME"] == str(stage)
    assert (stage / ".gemini" / "config").is_symlink()
    assert (stage / ".gemini" / "config").resolve() == home_cfg.resolve()
    assert (stage / "config").is_symlink()
    assert (stage / "config").resolve() == home_cfg.resolve()

    cli_token = stage / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    assert cli_token.is_file() and not cli_token.is_symlink()
    if os.name != "nt":
        assert (cli_token.stat().st_mode & 0o777) == 0o600


def test_agy_stage_session_dir_standalone_links_home_dotfiles_and_skips_gemini_and_backup(
    provider,
):
    two_accounts(provider)
    real_home = Path.home()
    gitconfig = real_home / ".gitconfig"
    gitconfig.write_text("[user]\n\tname = Test\n", encoding="utf-8")
    ssh_dir = real_home / ".ssh"
    ssh_dir.mkdir(exist_ok=True)
    (ssh_dir / "config").write_text("Host *\n", encoding="utf-8")
    real_gemini = real_home / ".gemini"
    (real_gemini / "config").mkdir(parents=True, exist_ok=True)
    # Pre-create a non-symlink entry in the stage to verify it is not clobbered.
    existing_stage = provider.backup_dir / "sessions" / "1-one_example.com"
    existing_stage.mkdir(parents=True, exist_ok=True)
    (real_home / ".stage-owned").write_text("from-home", encoding="utf-8")
    (existing_stage / ".stage-owned").write_text("from-stage", encoding="utf-8")

    stage, _, env_updates = provider.stage_session_dir("1", ["chat"])
    assert env_updates["HOME"] == str(stage)
    assert env_updates["SSH_TTY"] == "/dev/ccswap-run"

    staged_gitconfig = stage / ".gitconfig"
    assert staged_gitconfig.is_symlink()
    assert staged_gitconfig.resolve() == gitconfig.resolve()
    assert staged_gitconfig.read_text(encoding="utf-8") == "[user]\n\tname = Test\n"

    staged_ssh = stage / ".ssh"
    assert staged_ssh.is_symlink()
    assert staged_ssh.resolve() == ssh_dir.resolve()
    assert (staged_ssh / "config").read_text(encoding="utf-8") == "Host *\n"

    staged_gemini = stage / ".gemini"
    assert staged_gemini.is_dir() and not staged_gemini.is_symlink()
    assert staged_gemini.resolve() != real_gemini.resolve()

    # The top-level entry containing the backup dir (and stage) must not self-link.
    backup_top = provider.backup_dir.resolve().relative_to(real_home.resolve()).parts[0]
    assert not (stage / backup_top).exists() and not (stage / backup_top).is_symlink()

    # Existing non-symlink entry in the stage is preserved.
    staged_owned = stage / ".stage-owned"
    assert staged_owned.is_file() and not staged_owned.is_symlink()
    assert staged_owned.read_text(encoding="utf-8") == "from-stage"


def test_agy_stage_session_dir_standalone_ignores_per_entry_link_oserror(provider, monkeypatch):
    two_accounts(provider)
    real_home = Path.home()
    gitconfig = real_home / ".gitconfig"
    gitconfig.write_text("[user]\n", encoding="utf-8")
    (real_home / ".unreadable").write_text("x", encoding="utf-8")

    real_ensure_symlink = agy._ensure_symlink

    def flaky_ensure_symlink(link_path: Path, target: Path) -> None:
        if link_path.name == ".unreadable":
            raise OSError("simulated permission failure")
        real_ensure_symlink(link_path, target)

    monkeypatch.setattr(agy, "_ensure_symlink", flaky_ensure_symlink)

    stage, _, _ = provider.stage_session_dir("1", ["chat"])
    assert (stage / ".gitconfig").is_symlink()
    assert (stage / ".gitconfig").resolve() == gitconfig.resolve()
    assert not (stage / ".unreadable").exists() and not (stage / ".unreadable").is_symlink()


def test_agy_stage_session_dir_gemini_dir_does_not_link_home_entries(provider, tmp_path):
    two_accounts(provider)
    real_home = Path.home()
    (real_home / ".gitconfig").write_text("[user]\n", encoding="utf-8")
    (real_home / ".ssh").mkdir(exist_ok=True)
    profile = tmp_path / "t3-profile"
    (profile / "config").mkdir(parents=True)

    stage, _, env_updates = provider.stage_session_dir(
        "1", ["acp", "--gemini-dir", str(profile), "--app-data-dir", "antigravity-acp"]
    )
    assert "HOME" not in env_updates
    assert "SSH_TTY" not in env_updates
    assert not (stage / ".gitconfig").exists() and not (stage / ".gitconfig").is_symlink()
    assert not (stage / ".ssh").exists() and not (stage / ".ssh").is_symlink()


def test_agy_stage_session_dir_concurrent_calls_safe(provider, tmp_path):
    two_accounts(provider)
    profile = tmp_path / "t3-profile"
    cfg_dir = profile / "config"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"agent-tincan": {"command": "/bin/tincan"}}})
    )
    tag = hashlib.sha256(str(profile.resolve()).encode("utf-8")).hexdigest()[:12]
    existing_stage = provider.backup_dir / "sessions" / f"1-one_example.com-{tag}"
    stale_cfg = existing_stage / "config"
    stale_cfg.mkdir(parents=True)
    (stale_cfg / ".migrated").write_text("")
    (stale_cfg / "mcp_config.json").write_text("")

    def run_once():
        return provider.stage_session_dir(
            "1",
            ["acp", "--gemini-dir", str(profile), "--app-data-dir", "antigravity-acp"],
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: run_once(), range(4)))

    for stage, _, _ in results:
        assert stage == existing_stage
        assert (stage / "config").is_symlink()
        assert (stage / "config").resolve() == cfg_dir.resolve()


@pytest.mark.parametrize("mode", ["gemini-dir", "standalone"])
def test_agy_stage_session_dir_persists_refreshed_staged_token_without_touching_matching_files(
    provider, tmp_path, monkeypatch, mode
):
    two_accounts(provider)
    if mode == "gemini-dir":
        profile = tmp_path / "t3-profile"
        (profile / "config").mkdir(parents=True)
        tail = ["acp", "--gemini-dir", str(profile), "--app-data-dir", "antigravity-acp"]
    else:
        fake_home = tmp_path / "home"
        fake_home.mkdir()
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
        tail = ["chat"]

    stage, _, _ = provider.stage_session_dir("1", tail)
    if mode == "gemini-dir":
        refreshed_path = stage / "antigravity-acp" / "antigravity-oauth-token"
        sibling_path = stage / "antigravity-cli" / "antigravity-oauth-token"
    else:
        refreshed_path = stage / agy._RELATIVE_AUTH
        sibling_path = stage / "antigravity-acp" / "antigravity-oauth-token"

    refreshed = auth()
    refreshed["token"]["refresh_token"] = "synthetic-session-rotated"
    refreshed["token"]["access_token"] = "synthetic-session-access"
    provider._write(refreshed_path, refreshed)
    before_stat = refreshed_path.stat()

    writes = []
    real_write = provider._write

    def record_write(path, document):
        writes.append(path)
        return real_write(path, document)

    monkeypatch.setattr(provider, "_write", record_write)

    provider.stage_session_dir("1", tail)

    assert json.loads(refreshed_path.read_text()) == refreshed
    assert json.loads(sibling_path.read_text()) == refreshed
    assert json.loads(provider._credential_path("1").read_text()) == refreshed
    assert refreshed_path not in writes
    assert refreshed_path.stat().st_ino == before_stat.st_ino
    assert refreshed_path.stat().st_mtime_ns == before_stat.st_mtime_ns

    # A subsequent launch with matching files touches nothing.
    writes.clear()
    provider.stage_session_dir("1", tail)
    assert writes == []


def test_agy_stage_session_dir_does_not_persist_staged_token_for_different_email(provider, tmp_path):
    two_accounts(provider)
    profile = tmp_path / "t3-profile"
    (profile / "config").mkdir(parents=True)
    tail = ["acp", "--gemini-dir", str(profile), "--app-data-dir", "antigravity-acp"]

    stage, _, _ = provider.stage_session_dir("1", tail)
    acp_token = stage / "antigravity-acp" / "antigravity-oauth-token"
    other_email = auth("two@example.com")
    other_email["token"]["refresh_token"] = "synthetic-other-email-rotated"
    provider._write(acp_token, other_email)

    provider.stage_session_dir("1", tail)

    assert json.loads(provider._credential_path("1").read_text()) == auth()
    assert json.loads(provider._credential_path("2").read_text()) == auth("two@example.com")
    assert json.loads(acp_token.read_text()) == auth()
    assert not list(provider.backup_dir.glob("refresh-conflict-1-*.json"))


def test_agy_stage_session_dir_records_refresh_conflict_when_backup_also_changed(provider, tmp_path):
    two_accounts(provider)
    profile = tmp_path / "t3-profile"
    (profile / "config").mkdir(parents=True)
    tail = ["acp", "--gemini-dir", str(profile), "--app-data-dir", "antigravity-acp"]

    stage, _, _ = provider.stage_session_dir("1", tail)
    acp_token = stage / "antigravity-acp" / "antigravity-oauth-token"

    # When only the backup advanced since the last stage, staging adopts it without rolling back.
    newer_backup = auth()
    newer_backup["token"]["refresh_token"] = "synthetic-backup-v2"
    provider._write(provider._credential_path("1"), newer_backup)
    provider.stage_session_dir("1", tail)
    assert json.loads(provider._credential_path("1").read_text()) == newer_backup
    assert json.loads(acp_token.read_text()) == newer_backup

    # When both the staged token and the backup diverged since the last stage, emit a refresh-conflict.
    session_refreshed = auth()
    session_refreshed["token"]["refresh_token"] = "synthetic-session-fork"
    backup_changed = auth()
    backup_changed["token"]["refresh_token"] = "synthetic-backup-fork"
    provider._write(acp_token, session_refreshed)
    provider._write(provider._credential_path("1"), backup_changed)

    with pytest.raises(agy.AgyError, match="recovery"):
        provider.stage_session_dir("1", tail)

    assert json.loads(provider._credential_path("1").read_text()) == backup_changed
    assert json.loads(acp_token.read_text()) == session_refreshed
    conflicts = list(provider.backup_dir.glob("refresh-conflict-1-*.json"))
    assert len(conflicts) == 1
    assert json.loads(conflicts[0].read_text()) == session_refreshed
    assert provider._usage_cache("1")["recovery"] == {
        "kind": "refresh-conflict",
        "path": str(conflicts[0].absolute()),
    }


def test_agy_stage_session_dir_refuses_while_recovery_is_pending(provider, tmp_path):
    two_accounts(provider)
    profile = tmp_path / "t3-profile"
    (profile / "config").mkdir(parents=True)
    tail = ["acp", "--gemini-dir", str(profile), "--app-data-dir", "antigravity-acp"]
    stage, _, _ = provider.stage_session_dir("1", tail)
    acp_token = stage / "antigravity-acp" / "antigravity-oauth-token"

    pending = provider.backup_dir / "refresh-conflict-1-pending.json"
    newer = auth()
    newer["token"]["refresh_token"] = "synthetic-pending-newer"
    provider._write(pending, newer)
    provider._record_recovery("1", provider._usage_cache("1"), agy.UsageRecovery(
        "refresh-conflict", str(pending.absolute())))
    marker = dict(provider._usage_cache("1"))

    # A staged token that would otherwise raise a fresh conflict.
    session_fork = auth()
    session_fork["token"]["refresh_token"] = "synthetic-session-fork"
    backup_fork = auth()
    backup_fork["token"]["refresh_token"] = "synthetic-backup-fork"
    provider._write(acp_token, session_fork)
    provider._write(provider._credential_path("1"), backup_fork)

    with pytest.raises(agy.AgyError, match="recovery"):
        provider.stage_session_dir("1", tail)

    # Nothing is staged, saved, or re-marked while the old recovery is pending.
    assert json.loads(acp_token.read_text()) == session_fork
    assert json.loads(provider._credential_path("1").read_text()) == backup_fork
    assert list(provider.backup_dir.glob("refresh-conflict-1-*.json")) == [pending]
    assert provider._usage_cache("1") == marker


def test_agy_stage_session_dir_merges_access_token_only_divergence_without_conflict(provider, tmp_path):
    two_accounts(provider)
    profile = tmp_path / "t3-profile"
    tail = ["acp", "--gemini-dir", str(profile), "--app-data-dir", "antigravity-acp"]
    stage, _, _ = provider.stage_session_dir("1", tail)
    acp_token = stage / "antigravity-acp" / "antigravity-oauth-token"

    # Both the live session and the backup refreshed their 1-hour access_token
    # independently while keeping the exact same refresh_token.
    session_copy = auth()
    session_copy["token"]["access_token"] = "access-session-newer"
    session_copy["token"]["expiry"] = "2030-01-01T02:00:00Z"
    backup_copy = auth()
    backup_copy["token"]["access_token"] = "access-backup-older"
    backup_copy["token"]["expiry"] = "2030-01-01T01:00:00Z"
    provider._write(acp_token, session_copy)
    provider._write(provider._credential_path("1"), backup_copy)

    provider.stage_session_dir("1", tail)

    assert json.loads(provider._credential_path("1").read_text()) == session_copy
    assert json.loads(acp_token.read_text()) == session_copy
    assert not list(provider.backup_dir.glob("refresh-conflict-1-*.json"))
    assert provider._usage_cache("1")["recovery"] is None


def _stage_both_token_files(provider, tmp_path):
    two_accounts(provider)
    profile = tmp_path / "t3-profile"
    (profile / "config").mkdir(parents=True)
    tail = ["acp", "--gemini-dir", str(profile), "--app-data-dir", "antigravity-acp"]
    stage, _, _ = provider.stage_session_dir("1", tail)
    return tail, stage / "antigravity-acp" / "antigravity-oauth-token", stage / "antigravity-cli" / "antigravity-oauth-token"


def test_agy_stage_session_dir_conflicts_when_both_staged_tokens_rotate_differently(provider, tmp_path):
    tail, acp_token, cli_token = _stage_both_token_files(provider, tmp_path)
    acp_copy = auth()
    acp_copy["token"]["refresh_token"] = "synthetic-acp-rotated"
    cli_copy = auth()
    cli_copy["token"]["refresh_token"] = "synthetic-cli-rotated"
    provider._write(acp_token, acp_copy)
    provider._write(cli_token, cli_copy)

    with pytest.raises(agy.AgyError, match="recovery"):
        provider.stage_session_dir("1", tail)

    # Neither rotated copy is lost: the backup is untouched and the other one is kept aside.
    assert json.loads(provider._credential_path("1").read_text()) == auth()
    assert json.loads(acp_token.read_text()) == acp_copy
    assert json.loads(cli_token.read_text()) == cli_copy
    conflicts = list(provider.backup_dir.glob("refresh-conflict-1-*.json"))
    assert len(conflicts) == 1
    assert json.loads(conflicts[0].read_text()) in (acp_copy, cli_copy)
    assert provider._usage_cache("1")["recovery"]["kind"] == "refresh-conflict"


@pytest.mark.parametrize("rotated_in", ["acp", "cli"])
def test_agy_stage_session_dir_keeps_the_rotated_copy_when_a_sibling_only_refreshed_access(
    provider, tmp_path, rotated_in
):
    tail, acp_token, cli_token = _stage_both_token_files(provider, tmp_path)
    rotated = auth()
    rotated["token"]["refresh_token"] = "synthetic-rotated"
    access_only = auth()
    access_only["token"]["access_token"] = "access-newer"
    access_only["token"]["expires_in"] = 3598
    provider._write(acp_token, rotated if rotated_in == "acp" else access_only)
    provider._write(cli_token, access_only if rotated_in == "acp" else rotated)

    with pytest.raises(agy.AgyError, match="recovery"):
        provider.stage_session_dir("1", tail)

    # The kept-aside copy must be the one that differs from the saved login, so
    # the marker is not mistaken for a false conflict and the rotation is not lost.
    [conflict] = provider.backup_dir.glob("refresh-conflict-1-*.json")
    assert json.loads(conflict.read_text()) == rotated


def test_agy_stage_session_dir_keeps_newest_access_token_across_staged_files(provider, tmp_path):
    tail, acp_token, cli_token = _stage_both_token_files(provider, tmp_path)
    newer = auth()
    newer["token"]["access_token"] = "access-newer"
    newer["token"]["expiry"] = "2030-01-01T02:00:00Z"
    older = auth()
    older["token"]["access_token"] = "access-older"
    older["token"]["expiry"] = "2030-01-01T01:00:00Z"
    provider._write(acp_token, newer)
    provider._write(cli_token, older)

    provider.stage_session_dir("1", tail)

    assert json.loads(provider._credential_path("1").read_text()) == newer
    assert json.loads(acp_token.read_text()) == newer
    assert json.loads(cli_token.read_text()) == newer
    assert not list(provider.backup_dir.glob("refresh-conflict-1-*.json"))


def test_agy_cli_run_fail_closed_exits_3_and_passes_version_through(provider, monkeypatch, capsys):
    from ccswap import cli

    two_accounts(provider)
    capsys.readouterr()
    for num in ("1", "2"):
        provider._write(
            provider.backup_dir / f"usage-{num}.json",
            {
                "lastGood": _parsed_usage(0.0),
                "fetchedAt": time.time(),
                "attemptedAt": time.time(),
                "error": None,
                "recovery": None,
            },
        )
    exec_calls = []
    monkeypatch.setattr(cli, "_exec_agy", lambda tail, env: exec_calls.append((tail, env)))
    monkeypatch.setattr(cli.paths, "get_backup_root", lambda: provider.backup_dir.parent)
    monkeypatch.setattr(agy, "AgyAccountSwitcher", lambda debug=False: provider)

    with pytest.raises(SystemExit) as exc:
        cli._agy_run_command(["run", "--auto-pick", "--fail-closed", "--quiet", "--", "acp"])
    assert exc.value.code == 3
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "--fail-closed" in captured.err
    assert exec_calls == []

    # --fail-closed implies auto-pick: without --auto-pick it still refuses plain agy.
    with pytest.raises(SystemExit) as exc:
        cli._agy_run_command(["run", "--fail-closed", "--quiet", "--", "acp"])
    assert exc.value.code == 3
    assert exec_calls == []

    cli._agy_run_command(["run", "--auto-pick", "--fail-closed", "--quiet", "--", "--version"])
    assert exec_calls == [(["--version"], {})]


def test_agy_cli_run_fail_closed_uses_guard_block_threshold_as_ceiling(
    provider, monkeypatch, capsys
):
    from ccswap import cli
    from ccswap.settings import set_setting

    two_accounts(provider)
    backup_root = provider.backup_dir.parent

    def set_remaining(num: str, remaining: float) -> None:
        provider._write(
            provider.backup_dir / f"usage-{num}.json",
            {
                "lastGood": _parsed_usage(remaining),
                "fetchedAt": time.time(),
                "attemptedAt": time.time(),
                "error": None,
                "recovery": None,
            },
        )

    staged, exec_calls = [], []
    monkeypatch.setattr(cli, "_exec_agy", lambda tail, env: exec_calls.append((tail, env)))
    monkeypatch.setattr(cli.paths, "get_backup_root", lambda: backup_root)
    monkeypatch.setattr(agy, "AgyAccountSwitcher", lambda debug=False: provider)
    monkeypatch.setattr(
        provider,
        "stage_session_dir",
        lambda num, tail: staged.append(num) or (None, tail, {"STAGED": num}),
    )

    # Default guard.blockThreshold is 98: accounts at 99.9% are refused (exit 3).
    set_remaining("1", 0.001)
    set_remaining("2", 0.001)
    capsys.readouterr()
    with pytest.raises(SystemExit) as exc:
        cli._agy_run_command(["run", "--auto-pick", "--fail-closed", "--quiet", "--", "acp"])
    assert exc.value.code == 3
    assert staged == []
    assert exec_calls == []

    # Account 2 at 97% (above 90% autoswitch threshold, below 98% guard ceiling) is picked.
    set_remaining("2", 0.03)
    cli._agy_run_command(["run", "--auto-pick", "--fail-closed", "--quiet", "--", "acp"])
    assert staged == ["2"]
    assert exec_calls == [(["acp"], {"STAGED": "2"})]

    # Lowering guard.blockThreshold to 95 rejects the 97% account and picks a 94% one.
    set_setting(backup_root, "guard.blockThreshold", "95")
    staged.clear()
    exec_calls.clear()
    with pytest.raises(SystemExit) as exc:
        cli._agy_run_command(["run", "--auto-pick", "--fail-closed", "--quiet", "--", "acp"])
    assert exc.value.code == 3
    assert staged == []
    assert exec_calls == []

    set_remaining("2", 0.06)
    cli._agy_run_command(["run", "--auto-pick", "--fail-closed", "--quiet", "--", "acp"])
    assert staged == ["2"]
    assert exec_calls == [(["acp"], {"STAGED": "2"})]

    # run.failClosed from settings enforces the same ceiling without --fail-closed.
    set_setting(backup_root, "run.failClosed", "true")
    set_remaining("2", 0.001)
    staged.clear()
    exec_calls.clear()
    with pytest.raises(SystemExit) as exc:
        cli._agy_run_command(["run", "--auto-pick", "--quiet", "--", "acp"])
    assert exc.value.code == 3
    assert staged == []
    assert exec_calls == []


def test_agy_cli_run_auto_pick_honours_per_window_gates(provider, monkeypatch, capsys):
    from ccswap import cli
    from ccswap.settings import set_setting

    two_accounts(provider)
    backup_root = provider.backup_dir.parent

    def set_usage(num: str, weekly: float, five_hour: float) -> None:
        payload = quota()
        for group in payload["command"]["data"]["groups"]:
            for bucket in group["buckets"]:
                bucket["remaining_fraction"] = weekly if bucket["window"] == "weekly" else five_hour
        provider._write(
            provider.backup_dir / f"usage-{num}.json",
            {
                "lastGood": agy.parse_usage(payload),
                "fetchedAt": time.time(),
                "attemptedAt": time.time(),
                "error": None,
                "recovery": None,
            },
        )

    staged, exec_calls = [], []
    monkeypatch.setattr(cli, "_exec_agy", lambda tail, env: exec_calls.append((tail, env)))
    monkeypatch.setattr(cli.paths, "get_backup_root", lambda: backup_root)
    monkeypatch.setattr(agy, "AgyAccountSwitcher", lambda debug=False: provider)
    monkeypatch.setattr(
        provider,
        "stage_session_dir",
        lambda num, tail: staged.append(num) or (None, tail, {"STAGED": num}),
    )

    # Account 1: weekly 80% used, 5h 10%. Account 2: weekly 50%, 5h 85%.
    # Under the flat 90% threshold both have room and account 1 ranks lower.
    set_usage("1", 0.20, 0.90)
    set_usage("2", 0.50, 0.15)
    capsys.readouterr()
    cli._agy_run_command(["run", "--auto-pick", "--quiet", "--", "acp"])
    assert staged == ["1"]

    # autoswitch.threshold7d=75 is the weekly gate AgyAutoSwitchEngine uses:
    # account 1 is over it, so account 2 is picked.
    set_setting(backup_root, "autoswitch.threshold7d", "75")
    staged.clear()
    exec_calls.clear()
    cli._agy_run_command(["run", "--auto-pick", "--quiet", "--", "acp"])
    assert staged == ["2"]

    # Both over the weekly gate, both under the 90% default: nothing is picked.
    set_usage("2", 0.20, 0.90)
    staged.clear()
    exec_calls.clear()
    cli._agy_run_command(["run", "--auto-pick", "--quiet", "--", "acp"])
    assert staged == []
    assert exec_calls == [(["acp"], {})]


def test_agy_cli_bare_run_stages_the_account_matching_the_native_login(provider, monkeypatch):
    from ccswap import cli

    two_accounts(provider)
    staged, exec_calls = [], []
    monkeypatch.setattr(cli, "_exec_agy", lambda tail, env: exec_calls.append((tail, env)))
    monkeypatch.setattr(cli.paths, "get_backup_root", lambda: provider.backup_dir.parent)
    monkeypatch.setattr(agy, "AgyAccountSwitcher", lambda debug=False: provider)
    monkeypatch.setattr(
        provider, "stage_session_dir", lambda num, tail: staged.append(num) or (None, tail, {"STAGED": num})
    )

    cli._agy_run_command(["run", "--quiet", "--", "acp"])
    assert staged == ["2"]
    assert exec_calls == [(["acp"], {"STAGED": "2"})]

    native(auth("unknown@example.com"))
    staged.clear()
    exec_calls.clear()
    cli._agy_run_command(["run", "--quiet", "--", "acp"])
    assert staged == []
    assert exec_calls == [(["acp"], {})]


def test_reap_orphan_tempdirs_removes_stale_updater_dirs_and_preserves_protected(provider):
    two_accounts(provider)
    stale_orphan = provider.backup_dir / "ccswap-agy-stale1"
    (stale_orphan / ".gemini/antigravity-cli/updater").mkdir(parents=True)
    status_file = stale_orphan / ".gemini/antigravity-cli/updater/update_status.json"
    status_file.write_text('{"success": true}')
    old = time.time() - 600
    for p in (status_file, status_file.parent, stale_orphan / ".gemini/antigravity-cli", stale_orphan / ".gemini", stale_orphan):
        os.utime(p, (old, old))

    fresh_orphan = provider.backup_dir / "ccswap-agy-fresh1"
    (fresh_orphan / ".gemini/antigravity-cli/updater").mkdir(parents=True)

    def age_tree(root):
        # Every entry is past the grace period, so only the guard under test
        # can keep the tree.
        for path in sorted(root.rglob("*"), reverse=True):
            os.utime(path, (old, old))
        os.utime(root, (old, old))

    with_token = provider.backup_dir / "ccswap-agy-withtoken"
    (with_token / agy._RELATIVE_AUTH).parent.mkdir(parents=True)
    (with_token / agy._RELATIVE_AUTH).write_text("{}")
    age_tree(with_token)

    recovery_dir = provider.backup_dir / "ccswap-agy-recovery"
    (recovery_dir / ".gemini/antigravity-cli/updater").mkdir(parents=True)
    age_tree(recovery_dir)
    provider._write(
        provider.backup_dir / "usage-1.json",
        {
            "lastGood": None,
            "fetchedAt": None,
            "attemptedAt": None,
            "error": None,
            "recovery": {
                "kind": "refresh-persistence",
                "path": str((recovery_dir / agy._RELATIVE_AUTH).absolute()),
            },
        },
    )

    with provider._lock():
        removed = provider._reap_orphan_tempdirs()

    assert removed == 1
    assert not stale_orphan.exists()
    assert fresh_orphan.exists()
    assert with_token.exists()
    assert recovery_dir.exists()


def test_reap_orphan_tempdirs_aborts_when_usage_file_unreadable(provider):
    two_accounts(provider)
    stale_orphan = provider.backup_dir / "ccswap-agy-stale2"
    stale_orphan.mkdir()
    old = time.time() - 600
    os.utime(stale_orphan, (old, old))
    (provider.backup_dir / "usage-1.json").write_text("{not valid json")

    with provider._lock():
        removed = provider._reap_orphan_tempdirs()

    assert removed == 0
    assert stale_orphan.exists()


def test_reap_orphan_tempdirs_leaves_symlinks_and_plain_files(provider, tmp_path):
    two_accounts(provider)
    old = time.time() - 600
    target = tmp_path / "outside-target"
    (target / "keep").mkdir(parents=True)
    os.utime(target, (old, old))
    link = provider.backup_dir / "ccswap-agy-link"
    link.symlink_to(target, target_is_directory=True)
    # Windows can't set a symlink's own times; the aged target still covers the case.
    if os.utime in os.supports_follow_symlinks:
        os.utime(link, (old, old), follow_symlinks=False)
    plain = provider.backup_dir / "ccswap-agy-plainfile"
    plain.write_text("not a dir")
    os.utime(plain, (old, old))

    with provider._lock():
        removed = provider._reap_orphan_tempdirs()

    assert removed == 0
    assert link.is_symlink()
    assert (target / "keep").is_dir()
    assert plain.read_text() == "not a dir"


def test_agy_auto_pick_falls_back_when_lease_lock_busy_and_uses_15s_timeouts(
    provider, monkeypatch, tmp_path
):
    from ccswap.exceptions import LockError

    two_accounts(provider)
    provider._write(
        provider.backup_dir / "usage-1.json",
        {
            "lastGood": _parsed_usage(0.05),
            "fetchedAt": time.time(),
            "attemptedAt": time.time(),
            "error": None,
            "recovery": None,
        },
    )
    provider._write(
        provider.backup_dir / "usage-2.json",
        {
            "lastGood": _parsed_usage(0.30),
            "fetchedAt": time.time(),
            "attemptedAt": time.time(),
            "error": None,
            "recovery": None,
        },
    )
    # Seed 3 short-lived leases on slot 2: with default 0% reserve, 70% used stays under 90%.
    sessions_dir = provider.backup_dir / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    now = time.time()
    (sessions_dir / ".launch-leases.json").write_text(
        json.dumps([
            {"slot": "2", "ts": now - 5},
            {"slot": "2", "ts": now - 3},
            {"slot": "2", "ts": now - 1},
        ]),
        encoding="utf-8",
    )

    seen_timeouts: list[tuple[str, float]] = []

    class BusyLeaseLock:
        def __init__(self, path, timeout=10.0):
            seen_timeouts.append((Path(path).name, timeout))

        def __enter__(self):
            raise LockError("Failed to acquire lock - another instance may be running")

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(agy, "FileLock", BusyLeaseLock)
    from ccswap.settings import load_run_settings

    run_cfg = load_run_settings(provider.backup_dir.parent)
    picked = provider.auto_pick_account(
        threshold=90.0,
        reserve_5h=run_cfg.reserve_percent_5h,
        reserve_7d=run_cfg.reserve_percent_7d,
        record_lease=True,
    )
    assert picked is not None
    assert picked[0] == "2"
    assert seen_timeouts == [(".launch-leases.lock", 15.0)]
    # Busy lock must not append a 4th lease without holding the lock.
    leases_after = json.loads((sessions_dir / ".launch-leases.json").read_text(encoding="utf-8"))
    assert len(leases_after) == 3

    stage_timeouts: list[tuple[str, float]] = []

    class RecordingLock:
        def __init__(self, path, timeout=10.0):
            stage_timeouts.append((Path(path).name, timeout))

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(agy, "FileLock", RecordingLock)
    provider.stage_session_dir("2", ["--gemini-dir", str(tmp_path / "profile")])
    assert any(
        name.startswith(".stage-") and timeout == agy._STAGE_LOCK_TIMEOUT_S
        for name, timeout in stage_timeouts
    )


def test_exec_agy_reuses_shared_cli_lookup(monkeypatch, tmp_path):
    """``agy run`` resolves the binary through ``agy.resolve_cli`` with the install link."""
    monkeypatch.setattr(agy.shutil, "which", lambda name: None)
    monkeypatch.setattr(cli.os, "execvpe", lambda *args: pytest.fail("missing CLI started"))
    with pytest.raises(agy.AgyError) as raised:
        cli._exec_agy(["--version"], {})
    assert str(raised.value) == agy._CLI_MISSING

    fake = tmp_path / "agy"
    monkeypatch.setattr(agy.shutil, "which", lambda name: str(fake))
    calls = []
    monkeypatch.setattr(cli.sys, "platform", "darwin")
    monkeypatch.setattr(cli.os, "execvpe", lambda binary, argv, env: calls.append((binary, argv)))
    cli._exec_agy(["--version"], {"SSH_TTY": "/dev/ccswap-run"})
    assert calls == [(str(fake.absolute()), [str(fake.absolute()), "--version"])]


def test_agy_staged_env_names_exist_in_installed_agy(provider, tmp_path):
    """Every env name staged for agy must appear in the real binary.

    The other tests mock agy, so a name agy never reads would pass them while
    token isolation quietly fell back to the Keychain. Skips without agy.
    """
    binary = _REAL_AGY
    if binary is None:
        pytest.skip("agy is not installed")
    two_accounts(provider)
    profile = tmp_path / "profile"
    _, _, acp_env = provider.stage_session_dir("1", ["acp", "--gemini-dir", str(profile)])
    names = set(acp_env)
    data = Path(binary).resolve().read_bytes()
    missing = sorted(name for name in names if name.encode("ascii") not in data)
    assert missing == []


def test_agy_stage_lock_outwaits_account_lock_held_by_usage_poll(provider, tmp_path, monkeypatch):
    # Staging waits for the account lock while holding the stage lock, so a
    # second launch of the same stage must wait at least as long as a usage
    # poll can hold the account lock, or it fails during a slow poll.
    two_accounts(provider)
    profile = tmp_path / "t3-profile"
    (profile / "antigravity-acp").mkdir(parents=True)
    timeouts = {}
    real_lock = agy.FileLock

    def recording_lock(path, *args, **kwargs):
        timeouts[Path(path).name] = kwargs.get("timeout", args[0] if args else None)
        return real_lock(path, *args, **kwargs)

    monkeypatch.setattr(agy, "FileLock", recording_lock)
    provider.stage_session_dir(
        "2",
        ["acp", "--gemini-dir", str(profile), "--app-data-dir", "antigravity-acp"],
    )
    stage_timeout = next(v for k, v in timeouts.items() if k.startswith(".stage-"))
    account_timeout = timeouts[provider.lock_file.name]
    assert stage_timeout > account_timeout


def test_parse_usage_skips_full_bucket_without_reset_time():
    data = quota()
    bucket = data["command"]["data"]["groups"][1]["buckets"][1]
    bucket.update(remaining_fraction=1, reset_time=None)
    parsed = agy.parse_usage(data)
    names = [window["name"] for window in parsed["scoped"]]
    assert "Claude and GPT models · 5h" not in names
    assert "Claude and GPT models · weekly" in names


def test_parse_usage_rejects_missing_reset_time_on_used_bucket():
    data = quota()
    data["command"]["data"]["groups"][1]["buckets"][1]["reset_time"] = None
    with pytest.raises(agy.AgyError):
        agy.parse_usage(data)


def test_parse_usage_skips_full_bucket_with_reset_time_absent():
    data = quota()
    bucket = data["command"]["data"]["groups"][1]["buckets"][1]
    bucket["remaining_fraction"] = 1
    del bucket["reset_time"]
    names = [window["name"] for window in agy.parse_usage(data)["scoped"]]
    assert "Claude and GPT models · 5h" not in names


def test_a_pass_is_due_for_changed_files_or_the_next_usage_poll(provider, monkeypatch):
    two_accounts(provider)
    snapshot = provider.accounts_snapshot()
    assert provider.snapshot_stamp() is None  # the Keychain leaves no file to watch
    oldest = min(acc.usage.last_attempt_at for acc in snapshot.accounts)
    assert provider.snapshot_due_at(snapshot) == oldest + agy._POLL_SECONDS
    assert provider.snapshot_due_at(snapshot, store_only=True) > oldest + agy._POLL_SECONDS
    monkeypatch.setattr(agy, "sys", SimpleNamespace(platform="linux"))
    before = provider.snapshot_stamp()
    assert provider.snapshot_stamp() == before
    usage = provider.backup_dir / "usage-1.json"
    usage.write_text(usage.read_text() + " ")
    assert provider.snapshot_stamp() != before
