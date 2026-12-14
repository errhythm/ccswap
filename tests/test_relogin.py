"""``ccswap relogin``: renew a saved account's login in a throwaway profile."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ccswap.exceptions import ConfigError, ValidationError
from ccswap.models import Platform
from ccswap.switcher import ClaudeAccountSwitcher

ORG = "org-1"


def _creds(tag: str) -> str:
    return json.dumps({"claudeAiOauth": {
        "accessToken": f"sk-{tag}", "refreshToken": f"rt-{tag}",
        "expiresAt": 4_000_000_000_000,
    }})


@pytest.fixture
def switcher(temp_home: Path) -> ClaudeAccountSwitcher:
    s = ClaudeAccountSwitcher()
    s.platform = Platform.LINUX
    s._setup_directories()
    s._init_sequence_file()
    for num, email in ((1, "live@x.com"), (2, "old@x.com")):
        s._write_account_credentials(str(num), email, _creds(f"old-{num}"))
        data = s._get_sequence_data()
        data["accounts"][str(num)] = {
            "email": email, "organizationUuid": ORG, "organizationName": "Org",
            "added": "2024-01-01T00:00:00Z",
        }
        data["sequence"].append(num)
        s._write_json(s.sequence_file, data)
    (temp_home / ".claude.json").write_text(json.dumps({
        "oauthAccount": {"emailAddress": "live@x.com", "organizationUuid": ORG},
    }))
    return s


def _login_as(email: str, org: str = ORG, returncode: int = 0):
    """A fake ``claude auth login`` that signs the throwaway profile in."""
    calls = []

    def run(argv, env):
        calls.append((argv, env))
        profile = Path(env["CLAUDE_CONFIG_DIR"])
        (profile / ".claude.json").write_text(json.dumps({
            "oauthAccount": {"emailAddress": email, "organizationUuid": org},
        }))
        (profile / ".credentials.json").write_text(_creds("new"))
        return MagicMock(returncode=returncode)

    return run, calls


def _relogin(switcher, identifier, run, profile=None):
    profile = profile or {"uuid": "u", "email": "old@x.com", "organizationUuid": ORG}
    with patch("ccswap.switcher.shutil.which", return_value="/bin/claude"), \
            patch.object(subprocess, "run", side_effect=run), \
            patch("ccswap.oauth.fetch_oauth_profile", return_value=profile), \
            patch("ccswap.session.delete_macos_keychain_entry") as delete:
        try:
            switcher.relogin_account(identifier)
        finally:
            leftovers = list(switcher.backup_dir.glob("relogin-*"))
    return delete, leftovers


def test_saves_the_new_login_to_the_slot_and_cleans_up(switcher, monkeypatch):
    monkeypatch.setenv("CLAUDE_SECURESTORAGE_CONFIG_DIR", "")
    run, calls = _login_as("old@x.com")
    delete, leftovers = _relogin(switcher, "2", run)
    assert switcher._read_account_credentials("2", "old@x.com") == _creds("new")
    assert switcher._read_account_credentials("1", "live@x.com") == _creds("old-1")
    (argv, env), = calls
    assert argv == ["/bin/claude", "auth", "login", "--email", "old@x.com"]
    assert "CLAUDE_SECURESTORAGE_CONFIG_DIR" not in env
    assert Path(env["CLAUDE_CONFIG_DIR"]).parent == switcher.backup_dir
    delete.assert_called_once_with(Path(env["CLAUDE_CONFIG_DIR"]))
    assert leftovers == []


def test_the_file_backend_on_macos_still_reads_the_keychain(switcher):
    """Claude Code keeps a macOS login in the Keychain whatever ccswap's backend is."""
    switcher.platform = Platform.MACOS
    switcher.credential_backend = "file"
    run, _ = _login_as("old@x.com")
    with patch("ccswap.session.read_config_dir_credentials", return_value=_creds("kc")) as read:
        _relogin(switcher, "2", run)
    # The first read is the login capture; the backup write reads the profile after it.
    assert read.call_args_list[0].kwargs == {"strict_keychain": False, "use_keychain": True}
    assert switcher._read_account_credentials("2", "old@x.com") == _creds("kc")


@pytest.mark.parametrize("email, org", [("other@x.com", ORG), ("old@x.com", "org-2")])
def test_a_different_account_is_refused(switcher, email, org):
    run, _ = _login_as(email, org)
    with pytest.raises(ValidationError, match="not account 2"):
        _relogin(switcher, "2", run)
    assert switcher._read_account_credentials("2", "old@x.com") == _creds("old-2")
    assert list(switcher.backup_dir.glob("relogin-*")) == []


def test_a_token_owned_by_another_account_is_refused(switcher):
    run, _ = _login_as("old@x.com")
    with pytest.raises(ConfigError, match="does not belong"):
        _relogin(switcher, "2", run,
                 profile={"uuid": "u", "email": "other@x.com", "organizationUuid": ORG})
    assert switcher._read_account_credentials("2", "old@x.com") == _creds("old-2")


def test_a_failed_login_changes_nothing(switcher):
    run, _ = _login_as("old@x.com", returncode=1)
    with pytest.raises(ConfigError, match="exited with 1"):
        _relogin(switcher, "2", run)
    assert switcher._read_account_credentials("2", "old@x.com") == _creds("old-2")
    assert list(switcher.backup_dir.glob("relogin-*")) == []


def test_the_active_login_is_refused_before_any_login(switcher):
    run, calls = _login_as("live@x.com")
    with pytest.raises(ConfigError, match="active login"):
        _relogin(switcher, "1", run)
    assert calls == []


def test_a_slot_reused_during_the_login_is_not_overwritten(switcher):
    run, _ = _login_as("old@x.com")

    def run_then_reuse(argv, env):
        result = run(argv, env)
        data = switcher._get_sequence_data()
        data["accounts"]["2"]["email"] = "new-owner@x.com"
        switcher._write_json(switcher.sequence_file, data)
        return result

    with pytest.raises(ConfigError, match="changed during the login"):
        _relogin(switcher, "2", run_then_reuse)


def test_a_switch_to_the_slot_during_the_login_is_not_overwritten(switcher, temp_home):
    run, _ = _login_as("old@x.com")

    def run_then_switch(argv, env):
        result = run(argv, env)
        (temp_home / ".claude.json").write_text(json.dumps({
            "oauthAccount": {"emailAddress": "old@x.com", "organizationUuid": ORG},
        }))
        return result

    with pytest.raises(ConfigError, match="became the active login"):
        _relogin(switcher, "2", run_then_switch)
    assert switcher._read_account_credentials("2", "old@x.com") == _creds("old-2")


def test_a_setup_token_slot_is_refused_before_any_login(switcher):
    switcher._write_account_credentials("2", "old@x.com", json.dumps({"claudeAiOauth": {
        "accessToken": "sk-ant-oat01-x", "refreshToken": None, "expiresAt": None,
        "scopes": ["user:inference"],
    }}))
    run, calls = _login_as("old@x.com")
    with pytest.raises(ConfigError, match="holds a token"):
        _relogin(switcher, "2", run)
    assert calls == []


def test_the_live_login_not_the_label_decides_which_account_is_active(switcher):
    # .claude.json names slot 1, but the live login is slot 2's.
    with patch.object(
        ClaudeAccountSwitcher, "live_login_account", return_value=("old@x.com", ORG)
    ):
        run, calls = _login_as("old@x.com")
        with pytest.raises(ConfigError, match="active login"):
            _relogin(switcher, "2", run)
        assert calls == []

        run, _ = _login_as("live@x.com")
        _relogin(switcher, "1", run, {"uuid": "u", "email": "live@x.com", "organizationUuid": ORG})
        assert switcher._read_account_credentials("1", "live@x.com") == _creds("new")
