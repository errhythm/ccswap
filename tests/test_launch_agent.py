"""Tests for the launchd LaunchAgent that keeps ``cswap menubar`` alive.

``subprocess.run`` is patched throughout so the real ``launchctl`` is never
driven: these assert the argv this module *shapes* and how it reads launchctl's
replies, not launchd's behaviour. Every test pins ``home`` to a tmp path and
passes an explicit ``uid``, so nothing here depends on the machine it runs on
or writes outside the temp directory.
"""

from __future__ import annotations

import os
import plistlib
import stat
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

from ccswap import launch_agent
from ccswap.exceptions import ClaudeSwitchError

pytestmark = pytest.mark.real_launchctl  # subprocess.run is patched here instead

PROGRAM = ["/Users/x/.local/bin/cswap"]
UID = 501


@pytest.fixture(autouse=True)
def _on_macos():
    """The module refuses off-darwin; these tests exercise the darwin path."""
    with patch.object(launch_agent.sys, "platform", "darwin"):
        yield


def _completed(returncode: int = 0, stdout: str = "", stderr: str = ""):
    return subprocess.CompletedProcess(
        args=["launchctl"], returncode=returncode, stdout=stdout, stderr=stderr
    )


def _router(responses: dict[str, subprocess.CompletedProcess]):
    """Answer per launchctl subcommand, defaulting to success."""

    def run(argv, **kwargs):
        return responses.get(argv[1], _completed(0))

    return run


# --- plist shape -----------------------------------------------------------


def test_build_plist_is_parseable_and_runs_the_menubar_subcommand(tmp_path):
    parsed = plistlib.loads(launch_agent.build_plist(PROGRAM, home=tmp_path))
    assert parsed["Label"] == launch_agent.LABEL
    assert parsed["AssociatedBundleIdentifiers"] == ["com.ccswap.menubar"]
    assert parsed["ProgramArguments"] == [*PROGRAM, "menubar"]
    assert parsed["RunAtLoad"] is True


def test_build_plist_for_auto_runs_the_auto_subcommand(tmp_path):
    parsed = plistlib.loads(
        launch_agent.build_plist(PROGRAM, label=launch_agent.AUTO_LABEL, home=tmp_path)
    )
    assert parsed["Label"] == "com.ccswap.auto"
    assert parsed["ProgramArguments"] == [*PROGRAM, "auto"]
    assert parsed["RunAtLoad"] is True


def test_build_plist_for_auto_is_a_background_job(tmp_path):
    parsed = plistlib.loads(
        launch_agent.build_plist(PROGRAM, label=launch_agent.AUTO_LABEL, home=tmp_path)
    )
    assert parsed["ProcessType"] == "Background"


def test_build_plist_for_auto_logs_apart_from_the_menu_bar(tmp_path):
    parsed = plistlib.loads(
        launch_agent.build_plist(PROGRAM, label=launch_agent.AUTO_LABEL, home=tmp_path)
    )
    logs = tmp_path / "Library" / "Logs"
    assert parsed["StandardOutPath"] == str(logs / "com.ccswap.auto.log")
    assert parsed["StandardErrorPath"] == str(logs / "com.ccswap.auto.err")


def test_build_plist_keepalive_restarts_a_crash_but_respects_a_quit(tmp_path):
    """A bare `KeepAlive: True` would make the menu bar's Quit item a no-op.

    menubar.py's quit handler calls rumps.quit_application() — a clean exit(0)
    — so unconditional KeepAlive relaunches it immediately and the user has no
    way to stop the menu bar short of `launchctl bootout`.
    """
    parsed = plistlib.loads(launch_agent.build_plist(PROGRAM, home=tmp_path))
    assert parsed["KeepAlive"] == {"SuccessfulExit": False}


def test_build_plist_marks_the_agent_interactive_not_background(tmp_path):
    # Background would have launchd throttle a process that owns UI.
    parsed = plistlib.loads(launch_agent.build_plist(PROGRAM, home=tmp_path))
    assert parsed["ProcessType"] == "Interactive"


def test_build_plist_survives_paths_that_would_break_hand_written_xml(tmp_path):
    odd = tmp_path / "home & <co>"
    parsed = plistlib.loads(launch_agent.build_plist(PROGRAM, home=odd))
    assert parsed["StandardErrorPath"] == str(odd / "Library/Logs" / f"{launch_agent.LABEL}.err")


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="asserts POSIX path shapes; the agent only ever runs on macOS",
)
def test_build_plist_path_env_leads_with_the_programs_own_directory(tmp_path):
    parsed = plistlib.loads(launch_agent.build_plist(PROGRAM, home=tmp_path))
    assert parsed["EnvironmentVariables"]["PATH"].split(":")[0] == "/Users/x/.local/bin"


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="asserts POSIX path shapes; the agent only ever runs on macOS",
)
def test_build_plist_path_env_includes_the_user_bin_dir(tmp_path):
    # A uv tool install puts cswap's siblings in ~/.local/bin; launchd's own
    # default PATH does not include it.
    parsed = plistlib.loads(launch_agent.build_plist(PROGRAM, home=tmp_path))
    entries = parsed["EnvironmentVariables"]["PATH"].split(":")
    assert os.path.expanduser("~/.local/bin") in entries


def test_build_plist_path_env_keeps_the_launchd_defaults(tmp_path):
    parsed = plistlib.loads(launch_agent.build_plist(PROGRAM, home=tmp_path))
    entries = parsed["EnvironmentVariables"]["PATH"].split(":")
    assert {"/usr/bin", "/bin", "/usr/sbin", "/sbin"} <= set(entries)


def test_build_plist_forwards_only_the_proxy_and_cert_allowlist(tmp_path):
    # launchd does not inherit the installing shell's environment, so a proxy
    # set there never reaches the agent. Copy a fixed allowlist, not everything.
    env = {
        "HTTPS_PROXY": "http://proxy.example:3128",
        "https_proxy": "http://proxy.example:3128",
        "NO_PROXY": "",
        "SSL_CERT_FILE": "/etc/ssl/corp.pem",
        "ALL_PROXY": "socks5://proxy.example:1080",
        "AWS_SECRET_ACCESS_KEY": "hunter2",
    }
    parsed = plistlib.loads(launch_agent.build_plist(PROGRAM, home=tmp_path, env=env))
    forwarded = dict(parsed["EnvironmentVariables"])
    forwarded.pop("PATH")
    assert forwarded == {
        "HTTPS_PROXY": "http://proxy.example:3128",
        "https_proxy": "http://proxy.example:3128",
        "NO_PROXY": "",
        "SSL_CERT_FILE": "/etc/ssl/corp.pem",
    }


def test_build_plist_keeps_an_empty_value_that_cancels_its_uppercase_twin(tmp_path):
    # urllib reads an empty lowercase name as switching the uppercase one off,
    # so `https_proxy=` next to HTTPS_PROXY means "no proxy" in the shell.
    # Dropping the empty value would hand the agent the proxy the shell turned
    # off; launchd sets an empty string as an empty variable, so the agent's
    # urllib then sees exactly what the shell's did.
    env = {"HTTPS_PROXY": "http://proxy.example:3128", "https_proxy": ""}
    parsed = plistlib.loads(launch_agent.build_plist(PROGRAM, home=tmp_path, env=env))
    assert parsed["EnvironmentVariables"]["https_proxy"] == ""


def test_build_plist_for_auto_forwards_the_claude_config_dir(tmp_path):
    env = {
        "CLAUDE_CONFIG_DIR": "/Users/x/.claude-work",
        "CLAUDE_SECURESTORAGE_CONFIG_DIR": "/Users/x/.claude-work",
    }
    parsed = plistlib.loads(
        launch_agent.build_plist(
            PROGRAM, label=launch_agent.AUTO_LABEL, home=tmp_path, env=env
        )
    )
    assert parsed["EnvironmentVariables"]["CLAUDE_CONFIG_DIR"] == "/Users/x/.claude-work"
    assert (
        parsed["EnvironmentVariables"]["CLAUDE_SECURESTORAGE_CONFIG_DIR"]
        == "/Users/x/.claude-work"
    )


def test_build_plist_for_auto_skips_a_session_profile_config_dir(tmp_path):
    env = {"CLAUDE_CONFIG_DIR": "/Users/x/.claude-swap-backup/sessions/2-a_b.c"}
    parsed = plistlib.loads(
        launch_agent.build_plist(
            PROGRAM, label=launch_agent.AUTO_LABEL, home=tmp_path, env=env
        )
    )
    assert "CLAUDE_CONFIG_DIR" not in parsed["EnvironmentVariables"]


def test_build_plist_for_the_menu_bar_does_not_forward_the_claude_config_dir(tmp_path):
    env = {"CLAUDE_CONFIG_DIR": "/Users/x/.claude-work"}
    parsed = plistlib.loads(launch_agent.build_plist(PROGRAM, home=tmp_path, env=env))
    assert "CLAUDE_CONFIG_DIR" not in parsed["EnvironmentVariables"]


def test_build_plist_env_without_allowlisted_keys_is_just_path(tmp_path):
    parsed = plistlib.loads(
        launch_agent.build_plist(PROGRAM, home=tmp_path, env={"HOME": "/Users/x"})
    )
    assert list(parsed["EnvironmentVariables"]) == ["PATH"]


# --- program resolution ----------------------------------------------------


def test_resolve_program_prefers_the_console_script(tmp_path):
    script = tmp_path / "ccswap"
    script.write_text("#!/bin/sh\n")
    with patch.object(launch_agent.sys, "argv", [str(script)]):
        assert launch_agent.resolve_program() == [str(script)]


def test_resolve_program_keeps_the_symlink_and_does_not_follow_it(tmp_path):
    """`uv tool install` links ~/.local/bin/cswap into the tool's virtualenv.

    Resolving that symlink would pin the virtualenv-internal path, which a
    reinstall recreates — exactly the path this module exists to avoid.
    """
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    real = venv_bin / "ccswap"
    real.write_text("#!/bin/sh\n")
    link_dir = tmp_path / "local" / "bin"
    link_dir.mkdir(parents=True)
    link = link_dir / "ccswap"
    link.symlink_to(real)

    with patch.object(launch_agent.sys, "argv", [str(link)]):
        assert launch_agent.resolve_program() == [str(link)]


def test_resolve_program_makes_a_relative_argv0_absolute(tmp_path, monkeypatch):
    script = tmp_path / "ccswap"
    script.write_text("#!/bin/sh\n")
    monkeypatch.chdir(tmp_path)
    with patch.object(launch_agent.sys, "argv", ["./ccswap"]):
        result = launch_agent.resolve_program()
    assert result == [str(script)]
    assert Path(result[0]).is_absolute()


def test_resolve_program_falls_back_to_the_interpreter_without_a_script(tmp_path):
    with patch.object(launch_agent.sys, "argv", [str(tmp_path / "gone")]):
        with patch.object(launch_agent.shutil, "which", return_value=None):
            assert launch_agent.resolve_program() == [sys.executable, "-P", "-m", "ccswap"]


def test_menu_bar_without_a_console_script_uses_the_original_install(tmp_path, monkeypatch):
    from ccswap.update_check import INSTALL_PREFIX_ENV

    python = tmp_path / "bin" / "python"
    python.parent.mkdir()
    python.touch()
    monkeypatch.setenv(INSTALL_PREFIX_ENV, str(tmp_path))
    monkeypatch.setattr("ccswap.app_bundle.in_bundle", lambda: True)
    monkeypatch.setattr(launch_agent.sys, "argv", ["__main__.py"])
    monkeypatch.setattr(launch_agent.shutil, "which", lambda name: None)
    assert launch_agent.resolve_program() == [str(python), "-P", "-m", "ccswap"]


def test_resolve_program_ignores_an_argv0_that_is_not_cswap(tmp_path):
    # Running through pytest, argv[0] is the test runner — not a thing launchd
    # should be pointed at.
    other = tmp_path / "pytest"
    other.write_text("#!/bin/sh\n")
    found = tmp_path / "cswap"
    found.write_text("#!/bin/sh\n")
    with patch.object(launch_agent.sys, "argv", [str(other)]):
        with patch.object(launch_agent.shutil, "which", return_value=str(found)):
            assert launch_agent.resolve_program() == [str(found)]


# --- install ---------------------------------------------------------------


def test_menubar_login_switch_respects_an_existing_cli_registration(tmp_path):
    with patch.object(launch_agent, "_launchctl", return_value=_completed()) as launchctl:
        with patch.object(launch_agent, "is_loaded", return_value=False):
            launch_agent.install(home=tmp_path, program=PROGRAM, uid=UID)
        launchctl.reset_mock()
        path = launch_agent.plist_path(home=tmp_path)
        original = path.read_bytes()
        launch_agent.set_menubar_login(True, tmp_path)
        assert path.read_bytes() == original
        launch_agent.set_menubar_login(False, tmp_path)
        launch_agent.set_menubar_login(False, tmp_path)
        assert not path.exists()
        launchctl.assert_not_called()


def _stub_service_management(monkeypatch, status):
    """Fake Foundation/ServiceManagement; returns the paths the status lookup received."""
    import types

    seen = []
    foundation = types.SimpleNamespace(NSURL=types.SimpleNamespace(fileURLWithPath_=lambda p: ("url", p)))

    def status_for(url):
        seen.append(url[1])
        return status

    sm = types.SimpleNamespace(
        SMAppService=types.SimpleNamespace(statusForLegacyURL_=status_for),
        SMAppServiceStatusEnabled=1,
        SMAppServiceStatusRequiresApproval=2,
    )
    monkeypatch.setitem(sys.modules, "Foundation", foundation)
    monkeypatch.setitem(sys.modules, "ServiceManagement", sm)
    return seen


@pytest.mark.parametrize(("status", "expected"), [(1, "on"), (2, "requiresApproval")])
def test_menubar_login_status_maps_the_native_approval_state(tmp_path, monkeypatch, status, expected):
    path = launch_agent.plist_path(home=tmp_path)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"")
    seen = _stub_service_management(monkeypatch, status)
    assert launch_agent.menubar_login_status(tmp_path) == expected
    assert seen == [str(path)]


def test_menubar_login_status_without_the_native_api_trusts_the_plist(tmp_path, monkeypatch):
    path = launch_agent.plist_path(home=tmp_path)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"")
    monkeypatch.setitem(sys.modules, "ServiceManagement", None)  # import raises ImportError
    assert launch_agent.menubar_login_status(tmp_path) == "on"


def test_menubar_login_status_is_off_without_a_plist_and_never_asks_macos(tmp_path, monkeypatch):
    seen = _stub_service_management(monkeypatch, 2)
    assert launch_agent.menubar_login_status(tmp_path) == "off"
    assert seen == []


@pytest.mark.skipif(sys.platform != "darwin", reason="real ServiceManagement framework")
def test_menubar_login_status_names_exist_in_the_real_framework():
    # The stubs above can't catch a renamed selector or constant; the real module can.
    sm = pytest.importorskip("ServiceManagement")
    assert callable(sm.SMAppService.statusForLegacyURL_)
    assert sm.SMAppServiceStatusRequiresApproval == 2


def test_install_writes_the_plist_and_bootstraps_it(tmp_path):
    with patch.object(launch_agent.subprocess, "run") as run:
        run.side_effect = _router({"print": _completed(1)})
        result = launch_agent.install(home=tmp_path, program=PROGRAM, uid=UID)

    written = Path(result["plist"])
    assert written.exists()
    calls = [c.args[0] for c in run.call_args_list]
    assert ["launchctl", "bootstrap", f"gui/{UID}", str(written)] in calls


def test_install_for_auto_reports_the_auto_command(tmp_path):
    with patch.object(launch_agent.subprocess, "run") as run:
        run.side_effect = _router({"print": _completed(1)})
        result = launch_agent.install(
            label=launch_agent.AUTO_LABEL, home=tmp_path, program=PROGRAM, uid=UID
        )

    assert Path(result["plist"]).name == "com.ccswap.auto.plist"
    assert result["program"] == [*PROGRAM, "auto"]


def test_install_creates_the_log_directory(tmp_path):
    with patch.object(launch_agent.subprocess, "run") as run:
        run.side_effect = _router({"print": _completed(1)})
        result = launch_agent.install(home=tmp_path, program=PROGRAM, uid=UID)
    assert Path(result["stderr_log"]).parent.is_dir()


@pytest.mark.skipif(sys.platform == "win32", reason="asserts a POSIX file mode")
def test_install_writes_the_plist_owner_only(tmp_path):
    # A forwarded proxy URL can carry credentials, so the plist gets 0600
    # rather than whatever the umask leaves write_bytes with.
    with patch.object(launch_agent.subprocess, "run") as run:
        run.side_effect = _router({"print": _completed(1)})
        result = launch_agent.install(home=tmp_path, program=PROGRAM, uid=UID)
    assert stat.S_IMODE(Path(result["plist"]).stat().st_mode) == 0o600


def test_install_boots_out_first_when_already_loaded(tmp_path):
    # Without this, launchd refuses a reinstall with "service already loaded".
    with patch.object(launch_agent.subprocess, "run") as run, patch.object(
        launch_agent, "_wait_until_unloaded", return_value=True
    ):
        run.side_effect = _router({"print": _completed(0)})
        launch_agent.install(home=tmp_path, program=PROGRAM, uid=UID)

    subcommands = [c.args[0][1] for c in run.call_args_list]
    assert subcommands.index("bootout") < subcommands.index("bootstrap")


def test_install_does_not_boot_out_when_nothing_is_loaded(tmp_path):
    with patch.object(launch_agent.subprocess, "run") as run:
        run.side_effect = _router({"print": _completed(1)})
        launch_agent.install(home=tmp_path, program=PROGRAM, uid=UID)

    assert "bootout" not in [c.args[0][1] for c in run.call_args_list]


def test_install_waits_for_the_old_job_to_go_away_before_bootstrapping(tmp_path):
    """`bootout` can return before launchd has finished the teardown.

    A `bootstrap` inside that window fails with "Operation already in
    progress", so install polls until the job is actually gone.
    """
    prints = {"n": 0}

    def run(argv, **kwargs):
        if argv[1] == "print":
            prints["n"] += 1
            return _completed(0 if prints["n"] <= 3 else 1)
        return _completed(0)

    with patch.object(launch_agent.time, "sleep") as slept:
        with patch.object(launch_agent.subprocess, "run", side_effect=run) as ran:
            launch_agent.install(home=tmp_path, program=PROGRAM, uid=UID)

    assert slept.called, "did not wait for the old job at all"
    subcommands = [c.args[0][1] for c in ran.call_args_list]
    # every liveness check sits between the bootout and the bootstrap
    assert subcommands.index("bootout") < subcommands.index("bootstrap")
    assert subcommands.count("print") > 2


def test_wait_until_unloaded_gives_up_after_the_timeout(tmp_path):
    with patch.object(launch_agent.time, "sleep"):
        with patch.object(launch_agent.subprocess, "run") as run:
            run.side_effect = _router({"print": _completed(0)})
            assert launch_agent._wait_until_unloaded(uid=UID, timeout=0.0) is False


def test_install_names_the_lingering_predecessor_when_bootstrap_fails(tmp_path):
    with patch.object(launch_agent, "_wait_until_unloaded", return_value=False):
        with patch.object(launch_agent.subprocess, "run") as run:
            run.side_effect = _router(
                {"print": _completed(0), "bootstrap": _completed(5, stderr="Operation already in progress")}
            )
            with pytest.raises(ClaudeSwitchError, match="still shutting down"):
                launch_agent.install(home=tmp_path, program=PROGRAM, uid=UID)


def test_install_raises_with_launchctl_detail_when_bootstrap_fails(tmp_path):
    with patch.object(launch_agent.subprocess, "run") as run:
        run.side_effect = _router(
            {"print": _completed(1), "bootstrap": _completed(5, stderr="Input/output error")}
        )
        with pytest.raises(ClaudeSwitchError, match="Input/output error"):
            launch_agent.install(home=tmp_path, program=PROGRAM, uid=UID)


def test_install_refuses_off_macos(tmp_path):
    with patch.object(launch_agent.sys, "platform", "linux"):
        with pytest.raises(ClaudeSwitchError, match="only available on macOS"):
            launch_agent.install(home=tmp_path, program=PROGRAM, uid=UID)


# --- uninstall -------------------------------------------------------------


def test_uninstall_boots_out_and_removes_the_plist(tmp_path):
    target = launch_agent.plist_path(home=tmp_path)
    target.parent.mkdir(parents=True)
    target.write_bytes(b"x")

    with patch.object(launch_agent.subprocess, "run") as run:
        run.side_effect = _router({"print": _completed(0)})
        result = launch_agent.uninstall(home=tmp_path, uid=UID)

    assert result == {"label": launch_agent.LABEL, "was_loaded": True, "removed_plist": True}
    assert not target.exists()
    assert ["launchctl", "bootout", f"gui/{UID}/{launch_agent.LABEL}"] in [
        c.args[0] for c in run.call_args_list
    ]


def test_uninstall_is_quiet_when_nothing_is_installed(tmp_path):
    with patch.object(launch_agent.subprocess, "run") as run:
        run.side_effect = _router({"print": _completed(1)})
        result = launch_agent.uninstall(home=tmp_path, uid=UID)
    assert result["was_loaded"] is False and result["removed_plist"] is False


def test_uninstall_removes_a_plist_that_was_never_bootstrapped(tmp_path):
    target = launch_agent.plist_path(home=tmp_path)
    target.parent.mkdir(parents=True)
    target.write_bytes(b"x")
    with patch.object(launch_agent.subprocess, "run") as run:
        run.side_effect = _router({"print": _completed(1)})
        result = launch_agent.uninstall(home=tmp_path, uid=UID)
    assert result["removed_plist"] is True and not target.exists()


def test_uninstall_raises_when_bootout_fails_and_the_service_stays_loaded(tmp_path):
    with patch.object(launch_agent.subprocess, "run") as run:
        run.side_effect = _router({"print": _completed(0), "bootout": _completed(3, stderr="in use")})
        with pytest.raises(ClaudeSwitchError, match="in use"):
            launch_agent.uninstall(home=tmp_path, uid=UID)


def test_uninstall_tolerates_a_bootout_race_that_already_unloaded_it(tmp_path):
    # bootout returns non-zero because the job went away underneath it; the
    # follow-up print shows it gone, which is the outcome uninstall wants.
    calls = {"print": 0}

    def run(argv, **kwargs):
        if argv[1] == "print":
            calls["print"] += 1
            return _completed(0) if calls["print"] == 1 else _completed(1)
        if argv[1] == "bootout":
            return _completed(3, stderr="No such process")
        return _completed(0)

    with patch.object(launch_agent.subprocess, "run", side_effect=run):
        result = launch_agent.uninstall(home=tmp_path, uid=UID)
    assert result["was_loaded"] is True


# --- status ----------------------------------------------------------------


def test_status_reads_state_and_pid_from_launchctl_print(tmp_path):
    printed = "\tstate = running\n\tpid = 25026\n\tlast exit code = (never exited)\n"
    with patch.object(launch_agent.subprocess, "run") as run:
        run.side_effect = _router({"print": _completed(0, stdout=printed)})
        result = launch_agent.status(home=tmp_path, uid=UID)

    assert result["loaded"] is True
    assert result["state"] == "running"
    assert result["pid"] == 25026


def test_status_reports_not_loaded_without_inventing_a_pid(tmp_path):
    with patch.object(launch_agent.subprocess, "run") as run:
        run.side_effect = _router({"print": _completed(1)})
        result = launch_agent.status(home=tmp_path, uid=UID)
    assert result["loaded"] is False
    assert result["pid"] is None and result["state"] is None


def test_status_separates_installed_from_loaded(tmp_path):
    # A plist on disk that launchd has not been given is a real state, and the
    # difference is what tells a user to run --install-service again.
    target = launch_agent.plist_path(home=tmp_path)
    target.parent.mkdir(parents=True)
    target.write_bytes(b"x")
    with patch.object(launch_agent.subprocess, "run") as run:
        run.side_effect = _router({"print": _completed(1)})
        result = launch_agent.status(home=tmp_path, uid=UID)
    assert result["installed"] is True and result["loaded"] is False


def test_status_reads_the_jobs_own_state_not_a_nested_blocks(tmp_path):
    """Regression: real `launchctl print` repeats `state` inside sub-dicts.

    Observed on macOS 25.5.0 — the job prints `state = running`, then a
    `pid-local endpoints` block prints `state = active`. Taking the last match
    reported the endpoint's state as the service's.
    """
    printed = (
        "gui/501/com.ccswap.menubar = {\n"
        "\tactive count = 1\n"
        "\tstate = running\n"
        "\tpid = 25026\n"
        "\tpid-local endpoints = {\n"
        "\t\tstate = active\n"
        "\t\tpid = 999\n"
        "\t}\n"
        "}\n"
    )
    with patch.object(launch_agent.subprocess, "run") as run:
        run.side_effect = _router({"print": _completed(0, stdout=printed)})
        result = launch_agent.status(home=tmp_path, uid=UID)

    assert result["state"] == "running"
    assert result["pid"] == 25026


def test_status_keeps_multi_word_launchd_states(tmp_path):
    # Before the process spawns, launchd reports "spawn scheduled".
    with patch.object(launch_agent.subprocess, "run") as run:
        run.side_effect = _router({"print": _completed(0, stdout="\tstate = spawn scheduled\n")})
        result = launch_agent.status(home=tmp_path, uid=UID)
    assert result["state"] == "spawn scheduled"


def test_status_ignores_a_non_numeric_pid_line(tmp_path):
    with patch.object(launch_agent.subprocess, "run") as run:
        run.side_effect = _router({"print": _completed(0, stdout="\tpid = (none)\n")})
        result = launch_agent.status(home=tmp_path, uid=UID)
    assert result["pid"] is None


def test_build_plist_for_hub_serves_with_its_address_and_claude_profile(tmp_path):
    parsed = plistlib.loads(
        launch_agent.build_plist(
            PROGRAM, label=launch_agent.HUB_LABEL, home=tmp_path,
            env={"CLAUDE_CONFIG_DIR": "/Users/x/.claude-work"},
            extra_args=("--host", "127.0.0.1", "--port", "9000"),
        )
    )
    assert parsed["Label"] == "com.ccswap.hub"
    assert parsed["ProgramArguments"] == [*PROGRAM, "hub", "serve", "--host", "127.0.0.1", "--port", "9000"]
    assert parsed["ProcessType"] == "Background"
    assert parsed["EnvironmentVariables"]["CLAUDE_CONFIG_DIR"] == "/Users/x/.claude-work"


@pytest.mark.parametrize("label,home,forwarded", [
    (launch_agent.HUB_LABEL, "/Users/x/.codex-work", True),
    (launch_agent.HUB_LABEL, "/Users/x/.claude-swap-backup/codex/sessions/2-a_b.c", False),
    (launch_agent.AUTO_LABEL, "/Users/x/.codex-work", False),
])
def test_build_plist_forwards_codex_home_only_to_the_hub(tmp_path, label, home, forwarded):
    parsed = plistlib.loads(
        launch_agent.build_plist(PROGRAM, label=label, home=tmp_path, env={"CODEX_HOME": home})
    )
    assert ("CODEX_HOME" in parsed["EnvironmentVariables"]) is forwarded


# --- restart_running -------------------------------------------------------


def _launchd(pids):
    """launchctl stub: `print` shows each label's next pid from ``pids`` (none
    when missing or used up); every other command succeeds."""
    pids = {label: iter(seq) for label, seq in pids.items()}

    def run(argv, **kwargs):
        if argv[1] == "print":
            pid = next(pids.get(argv[2].rsplit("/", 1)[1], iter(())), None)
            return _completed(0, stdout=f"\tstate = running\n\tpid = {pid}\n" if pid
                              else "\tstate = not running\n")
        return _completed(0)

    return patch.object(launch_agent.subprocess, "run", side_effect=run)


def _kicks(mock):
    return [c.args[0] for c in mock.call_args_list if c.args[0][1] == "kickstart"]


@pytest.mark.skipif(sys.platform == "win32", reason="no SIGUSR1 on Windows")
def test_restart_running_restarts_only_services_with_a_process(tmp_path):
    # The menu bar and the hub run; `auto` is loaded but exited (a deliberate
    # Quit keeps it registered).
    (tmp_path / launch_agent.RESTART_MARKER).write_text("42")
    with (
        _launchd({launch_agent.LABEL: [42], launch_agent.HUB_LABEL: [43]}) as mock,
        patch.object(launch_agent.os, "kill") as kill,
    ):
        restarted = launch_agent.restart_running(uid=UID, backup_dir=tmp_path)
    assert restarted == {launch_agent.LABEL: True, launch_agent.HUB_LABEL: True}
    assert _kicks(mock) == [["launchctl", "kickstart", "-k", f"gui/{UID}/{launch_agent.HUB_LABEL}"]]
    # The menu bar restarts itself once no credential write is in flight.
    kill.assert_called_once_with(42, launch_agent.signal.SIGUSR1)


@pytest.mark.skipif(sys.platform == "win32", reason="no SIGUSR1 on Windows")
def test_restart_running_skips_the_named_services(tmp_path):
    # `ccswap upgrade` skips a menu bar the new build can't start.
    (tmp_path / launch_agent.RESTART_MARKER).write_text("42")
    with (
        _launchd({launch_agent.LABEL: [42], launch_agent.HUB_LABEL: [43]}) as mock,
        patch.object(launch_agent.os, "kill") as kill,
    ):
        restarted = launch_agent.restart_running(uid=UID, backup_dir=tmp_path, skip=(launch_agent.LABEL,))
    assert restarted == {launch_agent.HUB_LABEL: True}
    assert _kicks(mock) == [["launchctl", "kickstart", "-k", f"gui/{UID}/{launch_agent.HUB_LABEL}"]]
    kill.assert_not_called()


@pytest.mark.parametrize("marker", [None, "41", "junk"])
def test_restart_running_leaves_a_menubar_without_the_handler_alone(tmp_path, marker):
    # No marker, or another process's: an older build, which SIGUSR1 would kill.
    if marker is not None:
        (tmp_path / launch_agent.RESTART_MARKER).write_text(marker)
    with (
        _launchd({launch_agent.LABEL: [42]}) as mock,
        patch.object(launch_agent.os, "kill") as kill,
    ):
        restarted = launch_agent.restart_running(uid=UID, backup_dir=tmp_path)
    assert restarted == {launch_agent.LABEL: False}
    kill.assert_not_called()
    assert _kicks(mock) == []


def test_restart_running_lets_auto_finish_its_tick(tmp_path):
    # kickstart -k would SIGKILL `auto` 5s after SIGTERM, maybe mid-switch.
    with (
        _launchd({launch_agent.AUTO_LABEL: [7, 7, 7]}) as mock,  # running, then mid-tick twice
        patch.object(launch_agent.os, "kill") as kill,
        patch.object(launch_agent.time, "sleep"),
    ):
        restarted = launch_agent.restart_running(uid=UID, backup_dir=tmp_path)
    assert restarted == {launch_agent.AUTO_LABEL: True}
    kill.assert_called_once_with(7, launch_agent.signal.SIGTERM)
    assert _kicks(mock) == [["launchctl", "kickstart", f"gui/{UID}/{launch_agent.AUTO_LABEL}"]]


def test_restart_running_does_not_restart_auto_still_in_its_tick(tmp_path):
    with (
        _launchd({launch_agent.AUTO_LABEL: [7] * 10}) as mock,
        patch.object(launch_agent.os, "kill"),
        patch.object(launch_agent, "_AUTO_STOP_TIMEOUT_SECONDS", 0),
    ):
        restarted = launch_agent.restart_running(uid=UID, backup_dir=tmp_path)
    assert restarted == {launch_agent.AUTO_LABEL: False}
    assert _kicks(mock) == []


def test_restart_running_starts_auto_that_already_exited(tmp_path):
    with (
        _launchd({launch_agent.AUTO_LABEL: [7, None]}) as mock,
        patch.object(launch_agent.os, "kill", side_effect=ProcessLookupError),
        patch.object(launch_agent.time, "sleep"),
    ):
        restarted = launch_agent.restart_running(uid=UID, backup_dir=tmp_path)
    assert restarted == {launch_agent.AUTO_LABEL: True}
    assert _kicks(mock) == [["launchctl", "kickstart", f"gui/{UID}/{launch_agent.AUTO_LABEL}"]]


# --- the dashboard's Auto-switch toggle -------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="no os.getuid on Windows")
@pytest.mark.parametrize(
    "pids, installed, expected",
    [([7], True, "on"), ([None], True, "stopped"), (None, False, "off")],
)
def test_auto_state(pids, installed, expected):
    # Path.home() is the isolated test home.
    if installed:
        path = launch_agent.plist_path(launch_agent.AUTO_LABEL)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")
    with _launchd({launch_agent.AUTO_LABEL: pids} if pids else {}):
        assert launch_agent.auto_state() == expected


def test_auto_state_off_macos_never_asks_launchctl():
    with (
        patch.object(launch_agent.sys, "platform", "linux"),
        patch.object(launch_agent.subprocess, "run") as run,
    ):
        assert launch_agent.auto_state() == "unsupported"
    run.assert_not_called()


@contextmanager
def _auto_service(*pids):
    """``status`` reports ``pids`` in turn (then the last one again); yields the
    ``install`` mock."""
    seen = iter(pids)
    with (
        patch.object(launch_agent, "status", side_effect=lambda label: {"pid": next(seen, pids[-1])}),
        patch.object(launch_agent, "install") as install,
        patch.object(launch_agent.time, "sleep"),
        patch.object(launch_agent, "_AUTO_START_TIMEOUT_SECONDS", 0.05),
    ):
        yield install


@pytest.mark.skipif(sys.platform == "win32", reason="takes the real FileLock, which has no fcntl on Windows")
def test_set_auto_waits_until_the_service_holds_the_engine_lock(tmp_path):
    owner = tmp_path / ".autoswitch-claude.pid"
    with _auto_service(None, None, 7) as install:
        install.side_effect = lambda label: owner.write_text("7")
        launch_agent.set_auto(True, tmp_path)
    install.assert_called_once_with(launch_agent.AUTO_LABEL)


def test_set_auto_leaves_a_running_service_alone(tmp_path):
    with _auto_service(7) as install:
        launch_agent.set_auto(True, tmp_path)
    install.assert_not_called()


@pytest.mark.skipif(sys.platform == "win32", reason="takes the real FileLock, which has no fcntl on Windows")
def test_set_auto_says_when_the_service_does_not_stay_up(tmp_path):
    with _auto_service(None) as install, pytest.raises(ClaudeSwitchError, match="did not stay running"):
        launch_agent.set_auto(True, tmp_path)
    install.assert_called_once_with(launch_agent.AUTO_LABEL)


@pytest.mark.skipif(sys.platform == "win32", reason="takes the real FileLock, which has no fcntl on Windows")
def test_set_auto_installs_nothing_while_another_engine_runs(tmp_path):
    from ccswap.autoswitch import hold_engine_lock

    lock = hold_engine_lock(tmp_path, "claude", dry_run=False)
    (tmp_path / ".autoswitch-claude.pid").write_text("4242")
    try:
        with (
            _auto_service(None) as install,
            pytest.raises(ClaudeSwitchError, match=r"already running \(process 4242\)"),
        ):
            launch_agent.set_auto(True, tmp_path)
    finally:
        lock.release()
    install.assert_not_called()


def test_set_auto_off_lets_the_service_finish_its_check_first():
    order = []
    pids = iter([7, 7, None])  # running, mid-tick, gone
    with (
        patch.object(launch_agent, "status", side_effect=lambda *a: {"pid": next(pids)}),
        patch.object(launch_agent.os, "kill", side_effect=lambda *a: order.append(a)),
        patch.object(launch_agent, "uninstall", side_effect=order.append),
        patch.object(launch_agent, "_wait_until_unloaded"),
        patch.object(launch_agent.time, "sleep"),
    ):
        launch_agent.set_auto(False, Path("/unused"))
    assert order == [(7, launch_agent.signal.SIGTERM), launch_agent.AUTO_LABEL]
    assert next(pids, "used up") == "used up"
