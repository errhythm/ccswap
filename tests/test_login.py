"""``ccswap login``: add an account by signing in through Claude Code in a scratch profile."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ccswap import cli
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
def switcher(temp_home: Path, monkeypatch) -> ClaudeAccountSwitcher:
    # pytest's stdin is not a terminal; the code check has its own tests.
    monkeypatch.setattr(
        ClaudeAccountSwitcher, "_stdin_can_carry_code", staticmethod(lambda fd=0: True)
    )
    s = ClaudeAccountSwitcher()
    s.platform = Platform.LINUX
    s._setup_directories()
    s._init_sequence_file()
    for num, email in ((1, "live@x.com"), (2, "old@x.com")):
        s._write_account_credentials(str(num), email, _creds(f"old-{num}"))
        data = s._get_sequence_data()
        data["accounts"][str(num)] = {
            "email": email, "organizationUuid": ORG, "organizationName": "Org",
            "added": "2024-01-01T00:00:00Z", "alias": f"a{num}",
        }
        data["sequence"].append(num)
        data["activeAccountNumber"] = 1
        s._write_json(s.sequence_file, data)
    (temp_home / ".claude.json").write_text(json.dumps({
        "oauthAccount": {"emailAddress": "live@x.com", "organizationUuid": ORG},
    }))
    return s


def _sign_in_as(email: str, org: str = ORG, uuid: str = "u-new", returncode: int = 0):
    """A fake ``claude auth login`` that signs the scratch profile in."""
    calls = []

    def run(argv, env, cwd):
        calls.append((argv, env, cwd))
        profile = Path(env["CLAUDE_CONFIG_DIR"])
        (profile / ".claude.json").write_text(json.dumps({"oauthAccount": {
            "emailAddress": email, "organizationUuid": org,
            "organizationName": "Org", "accountUuid": uuid,
        }}))
        (profile / ".credentials.json").write_text(_creds("new"))
        return MagicMock(returncode=returncode)

    return run, calls


def _login(switcher, run, *, owner=None, **kwargs):
    with patch("ccswap.switcher.shutil.which", return_value="/bin/claude"), \
            patch.object(subprocess, "run", side_effect=run), \
            patch("ccswap.oauth.fetch_oauth_profile", return_value=owner), \
            patch("ccswap.session.delete_macos_keychain_entry") as delete:
        try:
            switcher.login_account(**kwargs)
        finally:
            leftovers = list(switcher.backup_dir.glob("login-*"))
    return delete, leftovers


def _owner(email, uuid="u-new"):
    return {"uuid": uuid, "email": email, "organizationUuid": ORG}


def test_a_new_account_gets_the_next_slot_and_the_live_login_is_untouched(
    switcher, monkeypatch, capsys
):
    for var in ("CLAUDE_SECURESTORAGE_CONFIG_DIR", "ANTHROPIC_API_KEY",
                "CLAUDE_CODE_OAUTH_REFRESH_TOKEN"):
        monkeypatch.setenv(var, "x")
    run, calls = _sign_in_as("new@x.com")
    delete, leftovers = _login(switcher, run, owner=_owner("new@x.com"))

    data = switcher._get_sequence_data()
    assert data["accounts"]["3"]["email"] == "new@x.com"
    assert data["accounts"]["3"]["uuid"] == "u-new"
    assert 3 in data["sequence"]
    assert data["activeAccountNumber"] == 1  # stored, not activated
    assert switcher._read_account_credentials("3", "new@x.com") == _creds("new")
    assert switcher._read_account_credentials("1", "live@x.com") == _creds("old-1")
    config = switcher.configs_dir / ".claude-config-3-new@x.com.json"
    assert json.loads(config.read_text())["oauthAccount"]["emailAddress"] == "new@x.com"

    (argv, env, cwd), = calls
    assert argv == ["/bin/claude", "auth", "login"]
    profile = Path(env["CLAUDE_CONFIG_DIR"])
    assert profile.parent == switcher.backup_dir and cwd == profile
    assert env["BROWSER"] == "true"
    assert env["ANTHROPIC_CONFIG_DIR"] == str(profile / "anthropic")
    for var in ("CLAUDE_SECURESTORAGE_CONFIG_DIR", "ANTHROPIC_API_KEY",
                "CLAUDE_CODE_OAUTH_REFRESH_TOKEN"):
        assert var not in env
    delete.assert_called_once_with(profile)
    assert leftovers == []
    assert "Added" in capsys.readouterr().out


def test_a_saved_account_not_in_use_gets_the_new_login_over_its_slot(switcher):
    run, _ = _sign_in_as("old@x.com")
    _login(switcher, run, owner=_owner("old@x.com"))

    data = switcher._get_sequence_data()
    assert sorted(data["accounts"]) == ["1", "2"]
    assert data["accounts"]["2"]["alias"] == "a2"  # the slot's settings stay
    assert data["accounts"]["2"]["uuid"] == "u-new"
    assert switcher._read_account_credentials("2", "old@x.com") == _creds("new")


def test_the_active_account_keeps_its_login(switcher, capsys):
    run, _ = _sign_in_as("live@x.com")
    _login(switcher, run, owner=_owner("live@x.com"))

    assert switcher._read_account_credentials("1", "live@x.com") == _creds("old-1")
    assert sorted(switcher._get_sequence_data()["accounts"]) == ["1", "2"]
    assert "Its login was kept" in capsys.readouterr().out


def test_the_live_login_not_the_label_decides_which_account_is_in_use(switcher, capsys):
    # .claude.json names slot 1, but the live login is slot 2's.
    with patch.object(
        ClaudeAccountSwitcher, "live_login_account", return_value=("old@x.com", ORG)
    ):
        run, _ = _sign_in_as("live@x.com")
        _login(switcher, run, owner=_owner("live@x.com"))
        assert switcher._read_account_credentials("1", "live@x.com") == _creds("new")

        run, _ = _sign_in_as("old@x.com")
        _login(switcher, run, owner=_owner("old@x.com"))
        assert switcher._read_account_credentials("2", "old@x.com") == _creds("old-2")
        assert "Its login was kept" in capsys.readouterr().out


def test_an_unsaved_live_login_is_left_to_add(switcher, temp_home, capsys):
    (temp_home / ".claude.json").write_text(json.dumps({
        "oauthAccount": {"emailAddress": "solo@x.com", "organizationUuid": ORG},
    }))
    run, _ = _sign_in_as("solo@x.com")
    _login(switcher, run, owner=_owner("solo@x.com"))

    assert sorted(switcher._get_sequence_data()["accounts"]) == ["1", "2"]
    assert "ccswap add" in capsys.readouterr().out


def test_nowhere_to_paste_the_code_stops_before_claude_starts(switcher, monkeypatch):
    monkeypatch.setattr(
        ClaudeAccountSwitcher, "_stdin_can_carry_code", staticmethod(lambda fd=0: False)
    )
    run, calls = _sign_in_as("new@x.com")
    with pytest.raises(ValidationError, match="nowhere to paste"):
        _login(switcher, run)
    assert calls == []
    assert list(switcher.backup_dir.glob("login-*")) == []


def test_browser_mode_needs_no_code_input_and_keeps_the_browser(switcher, monkeypatch):
    monkeypatch.setattr(
        ClaudeAccountSwitcher, "_stdin_can_carry_code", staticmethod(lambda fd=0: False)
    )
    monkeypatch.setenv("BROWSER", "firefox")
    run, calls = _sign_in_as("new@x.com")
    _login(switcher, run, owner=_owner("new@x.com"), open_browser=True)
    (_, env, _), = calls
    assert env["BROWSER"] == "firefox"
    assert "3" in switcher._get_sequence_data()["accounts"]


def test_a_sign_in_as_someone_other_than_the_email_changes_nothing(switcher):
    run, calls = _sign_in_as("other@x.com")
    with pytest.raises(ValidationError, match="not wanted@x.com"):
        _login(switcher, run, email="wanted@x.com")
    assert calls[0][0][-2:] == ["--email", "wanted@x.com"]
    assert sorted(switcher._get_sequence_data()["accounts"]) == ["1", "2"]


def test_a_slot_recording_another_account_id_is_left_alone(switcher):
    data = switcher._get_sequence_data()
    data["accounts"]["2"]["uuid"] = "u-old"
    switcher._write_json(switcher.sequence_file, data)
    run, _ = _sign_in_as("old@x.com", uuid="u-new")
    with pytest.raises(ValidationError, match="account ids|different account"):
        _login(switcher, run, owner=_owner("old@x.com"))
    assert switcher._read_account_credentials("2", "old@x.com") == _creds("old-2")


def test_an_alias_held_by_another_account_is_refused(switcher):
    run, _ = _sign_in_as("new@x.com")
    with pytest.raises(ValidationError, match="already used by account 1"):
        _login(switcher, run, owner=_owner("new@x.com"), alias="a1")
    assert "3" not in switcher._get_sequence_data()["accounts"]


def test_a_failed_sign_in_changes_nothing(switcher):
    run, _ = _sign_in_as("new@x.com", returncode=1)
    with pytest.raises(ConfigError, match="exited with 1"):
        _login(switcher, run)
    assert sorted(switcher._get_sequence_data()["accounts"]) == ["1", "2"]
    assert list(switcher.backup_dir.glob("login-*")) == []


class TestCodeInput:
    def test_a_pipe_can_carry_the_code(self):
        r, w = os.pipe()
        try:
            assert ClaudeAccountSwitcher._stdin_can_carry_code(r)
        finally:
            os.close(r)
            os.close(w)

    def test_the_null_device_and_a_file_cannot(self, tmp_path):
        for path in (os.devnull, tmp_path / "f"):
            Path(path).touch(exist_ok=True)
            fd = os.open(path, os.O_RDONLY)
            try:
                assert not ClaudeAccountSwitcher._stdin_can_carry_code(fd)
            finally:
                os.close(fd)

    def test_a_closed_descriptor_cannot(self):
        r, w = os.pipe()
        os.close(r)
        os.close(w)
        assert not ClaudeAccountSwitcher._stdin_can_carry_code(r)


class TestCli:
    def _run(self, argv):
        with patch("ccswap.cli.ClaudeAccountSwitcher") as switcher_cls, \
             patch.object(sys, "argv", ["claude-swap", *argv]), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch("ccswap.update_check.check_for_update", return_value=None):
            cli.main()
        return switcher_cls.return_value

    def test_login_forwards_its_options(self):
        switcher = self._run(["login", "--email", "a@x.com", "--alias", "w", "--browser"])
        switcher.login_account.assert_called_once_with(
            email="a@x.com", alias="w", open_browser=True
        )

    def test_bare_login(self):
        switcher = self._run(["login"])
        switcher.login_account.assert_called_once_with(
            email=None, alias=None, open_browser=False
        )

    def test_browser_needs_login(self, capsys):
        with pytest.raises(SystemExit):
            self._run(["list", "--browser"])
        assert "--browser can only be used with 'login'" in capsys.readouterr().err
