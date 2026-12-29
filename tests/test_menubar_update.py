"""Update prompts: the menu bar's banner and upgrade, and the CLI's one-time question."""

from __future__ import annotations

import signal
import subprocess
import sys
import threading

import pytest

from ccswap import menubar_classic, menubar_controller as mc, menubar_popover, update_check
from ccswap.exceptions import ConfigError
from ccswap.settings import set_setting
from tests.test_menubar_controller import env  # noqa: F401 - fixture

# conftest stubs this for every controller test; these exercise the real one.
_REAL_CHECK = mc.MenuBarController.__dict__["_check_update"]


@pytest.fixture(autouse=True)
def _mod_off(monkeypatch):
    """The developer's own Claude Code mod is never read or updated."""
    monkeypatch.setattr("ccswap.claude_integration.mod_version", lambda: None)


@pytest.fixture
def checked(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(mc.MenuBarController, "_check_update", _REAL_CHECK)
    monkeypatch.setattr(update_check, "available_update", lambda current: "9.0.0")
    return env


def test_menubar_shows_an_available_update(checked):
    assert checked.ctl.tick()
    assert checked.ctl.payload()["update"] == {"version": "9.0.0", "busy": False}
    rows = menubar_classic.menu_spec(checked.ctl)
    assert any(r.label == "Update to ccswap 9.0.0" and r.action == "start_upgrade" for r in rows)


def test_menubar_skips_the_check_when_updates_are_off(checked):
    set_setting(checked.root, "updates.check", "off")
    checked.ctl.tick()
    assert checked.ctl.payload()["update"] is None


def test_successful_upgrade_restarts_into_the_new_version(checked, monkeypatch):
    restarts = []
    monkeypatch.setattr(update_check, "upgrade_quietly", lambda current, *, classic: ("9.0.0", "Updated ccswap to 9.0.0."))
    monkeypatch.setattr(mc.MenuBarController, "_restart_after_update", lambda self, v: restarts.append(v))
    checked.ctl.tick()
    reply = menubar_popover.dispatch(checked.ctl, {"action": "upgrade"})
    assert reply["ok"] and restarts == ["9.0.0"]
    assert checked.ctl.payload()["update"] is None and checked.notes


def test_a_restart_request_goes_through_the_update_restart(checked, monkeypatch):
    # `ccswap upgrade` sends SIGUSR1; the handler only sets a flag, and the
    # next tick restarts through _restart_after_update, which quiesces first.
    restarts = []
    monkeypatch.setattr(mc.MenuBarController, "_restart_after_update", lambda self, v: restarts.append(v))
    checked.ctl.request_restart()
    assert restarts == []
    checked.ctl.tick()
    checked.ctl.tick()
    assert restarts == ["the new version"]


@pytest.fixture
def execs(env, monkeypatch):  # noqa: F811
    """What the restart would exec, in order with the work it must wait for."""
    order = []
    env.ctl._spawn = mc._spawn  # real threads, as in the app
    monkeypatch.setattr(update_check, "install_python", lambda: "python")
    monkeypatch.setattr(mc, "relaunch", lambda *a: order.append("exec"))
    monkeypatch.setattr(mc.signal, "signal", lambda *a: order.append(a))
    return order


def test_a_restart_request_waits_for_a_popover_switch(env, execs):  # noqa: F811
    gate = threading.Event()
    env.sw["claude"].switch_to = lambda number, **_: (gate.wait(5), execs.append("switched"))
    runner = menubar_popover.ActionRunner(env.ctl, lambda reply: None)
    runner.handle({"action": "switch", "provider": "claude", "number": 2})
    env.ctl.request_restart()
    threading.Timer(0.2, gate.set).start()
    env.ctl.tick()
    assert [e for e in execs if isinstance(e, str)] == ["switched", "exec"]


def test_a_restart_request_waits_for_the_classic_menus_install(env, execs, monkeypatch):  # noqa: F811
    gate = threading.Event()
    monkeypatch.setattr(update_check, "upgrade_quietly",
                        lambda current, *, classic: (gate.wait(5), execs.append("installed"), (None, "x"))[-1])
    assert env.ctl.start_upgrade()
    env.ctl.request_restart()
    threading.Timer(0.2, gate.set).start()
    env.ctl.tick()
    assert [e for e in execs if isinstance(e, str)] == ["installed", "exec"]


@pytest.mark.skipif(sys.platform == "win32", reason="no SIGUSR1 on Windows")
def test_quiesce_ignores_restart_requests_before_the_relaunch(env, execs):  # noqa: F811
    # The marker still names this pid until relaunch() exits, engines already stopped.
    assert env.ctl.quiesce()
    assert execs == [(signal.SIGUSR1, signal.SIG_IGN)]


def test_failed_upgrade_alerts_and_keeps_the_banner(checked, monkeypatch):
    monkeypatch.setattr(update_check, "upgrade_quietly", lambda current, *, classic: (None, "uv tool upgrade ccswap failed: boom"))
    checked.ctl.tick()
    assert menubar_popover.dispatch(checked.ctl, {"action": "upgrade"})["ok"] is False
    assert checked.alerts[-1][1].endswith("boom")
    assert checked.ctl.payload()["update"]["version"] == "9.0.0"


@pytest.mark.parametrize("on_disk, version", [("9.0.0", "9.0.0"), ("1.0.0", None)])
def test_upgrade_quietly_reports_what_landed(monkeypatch, on_disk, version):
    monkeypatch.setattr(update_check, "_detect_install_method", lambda: "uv")
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, "", ""))
    monkeypatch.setattr(update_check, "_installed_version_on_disk", lambda: on_disk)
    got, message = update_check.upgrade_quietly("1.0.0")
    assert got == version
    assert ("still at" in message) is (version is None)


@pytest.mark.parametrize("mod, on_disk, updated", [
    ("0.1.0", "9.0.0", True),
    ("9.0.0", "9.0.0", False),  # already matches ccswap
    (None, "9.0.0", False),  # off
    ("0.1.0", "1.0.0", False),  # ccswap's own upgrade didn't happen
])
def test_upgrade_quietly_updates_the_mod(monkeypatch, mod, on_disk, updated):
    calls = []
    monkeypatch.setattr(update_check, "_detect_install_method", lambda: "pipx")
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, "", ""))
    monkeypatch.setattr(update_check, "_installed_version_on_disk", lambda: on_disk)
    monkeypatch.setattr("ccswap.claude_integration.mod_version", lambda: mod)
    monkeypatch.setattr("ccswap.claude_integration.update_mod", lambda: calls.append(1) or "Mod updated.")
    _, message = update_check.upgrade_quietly("1.0.0")
    assert bool(calls) is updated
    assert ("Mod updated." in message) is updated


def test_mod_failure_still_restarts_into_the_new_version(monkeypatch):
    def fail():
        raise ConfigError("no network")

    monkeypatch.setattr(update_check, "_detect_install_method", lambda: "pipx")
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, "", ""))
    monkeypatch.setattr(update_check, "_installed_version_on_disk", lambda: "9.0.0")
    monkeypatch.setattr("ccswap.claude_integration.mod_version", lambda: "0.1.0")
    monkeypatch.setattr("ccswap.claude_integration.update_mod", fail)
    version, message = update_check.upgrade_quietly("1.0.0")
    assert version == "9.0.0"
    assert "Couldn't update the Claude Code mod" in message


@pytest.mark.parametrize("receipt, command", [
    ({"requirements": [{"name": "ccswap"}]},
     ["uv", "tool", "install", "--upgrade", "ccswap[menubar]"]),
    ({"requirements": [{"name": "ccswap", "specifier": "<2"}], "python": "3.13"},
     ["uv", "tool", "install", "--upgrade", "--python", "3.13", "ccswap[menubar]<2"]),
    ({"requirements": [{"name": "ccswap", "extras": ["menubar"]}]},
     ["uv", "tool", "upgrade", "ccswap"]),
    ({"requirements": [{"name": "ccswap"}], "options": {"exclude-newer-span": "P14D"}},
     ["uv", "tool", "upgrade", "ccswap"]),
    ({"requirements": [{"name": "ccswap"}, {"name": "rumps"}]},
     ["uv", "tool", "upgrade", "ccswap"]),
])
def test_menu_upgrade_preserves_uv_requirements(monkeypatch, receipt, command):
    monkeypatch.setattr(update_check, "_read_receipt", lambda: receipt)
    assert update_check._uv_menubar_upgrade_command() == command


@pytest.mark.parametrize("after", ["1.3.0", "1.4.0"])
def test_missing_gui_in_upgraded_install_keeps_the_menu_open(checked, monkeypatch, after):
    monkeypatch.setattr(update_check, "_detect_install_method", lambda: "uv")
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(update_check, "install_python", lambda: "/tool/bin/python")
    monkeypatch.setattr(update_check, "_installed_version_on_disk", lambda: after)
    monkeypatch.setattr("ccswap.__version__", "1.3.0")
    monkeypatch.setattr(checked.ctl, "_restart_after_update", lambda *a: pytest.fail("restarted"))

    def run(cmd, **kwargs):
        if cmd[0] == "/tool/bin/python":
            raise subprocess.CalledProcessError(1, cmd, stderr="No module named 'AppKit'")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", run)
    checked.ctl.tick()
    assert not menubar_popover.dispatch(checked.ctl, {"action": "upgrade"})["ok"]
    assert after in checked.alerts[-1][1] and "ccswap[menubar]" in checked.alerts[-1][1]
    assert checked.ctl.update and not checked.notes


def test_update_relaunch_preserves_explicit_classic_mode(env, monkeypatch):  # noqa: F811
    execs = []
    monkeypatch.setattr(sys, "argv", ["ccswap", "menubar", "--classic"])
    monkeypatch.setattr(update_check, "install_python", lambda: "/tool/bin/python")
    monkeypatch.setattr(env.ctl, "quiesce", lambda: True)
    monkeypatch.setattr(mc, "relaunch", lambda *args: execs.append(args))
    env.ctl._restart_after_update("1.4.0")
    assert execs == [("/tool/bin/python", ["menubar", "--classic"])]


@pytest.mark.parametrize("answer, upgraded", [("y", True), ("", False)])
def test_cli_offers_the_upgrade_once_per_version(monkeypatch, answer, upgraded):
    ran, asked = [], []
    for stream in ("stdin", "stdout", "stderr"):
        monkeypatch.setattr(f"sys.{stream}.isatty", lambda: True, raising=False)
    monkeypatch.setattr(update_check, "can_self_upgrade", lambda: True)
    monkeypatch.setattr(update_check, "available_update", lambda current: "9.0.0")
    monkeypatch.setattr(update_check, "run_self_upgrade", lambda current: ran.append(current) or 0)
    monkeypatch.setattr("builtins.input", lambda prompt: asked.append(prompt) or answer)
    assert update_check.ask_to_upgrade("1.0.0")
    assert not update_check.ask_to_upgrade("1.0.0")  # asked about 9.0.0 already
    assert len(asked) == 1 and bool(ran) is upgraded
    monkeypatch.setattr(update_check, "available_update", lambda current: "9.1.0")
    assert update_check.ask_to_upgrade("1.0.0")  # a newer release asks again


def test_cli_never_asks_without_a_terminal(monkeypatch):
    monkeypatch.setattr(update_check, "available_update", lambda current: "9.0.0")
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail("asked"))
    assert not update_check.ask_to_upgrade("1.0.0")


def test_wrapper_app_still_finds_the_uv_install(tmp_path, monkeypatch):
    """The menu bar runs from /Applications/ccswap Menubar.app, whose sys.prefix
    is the bundle; the Update button must still see the uv install it came from."""
    from ccswap import app_bundle

    install = tmp_path / ".local" / "share" / "uv" / "tools" / "ccswap"
    (install / "bin").mkdir(parents=True)
    (install / "bin" / "python").write_text("")
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "ccswap Menubar.app" / "Contents"))
    monkeypatch.setenv(update_check.INSTALL_PREFIX_ENV, str(install))
    monkeypatch.setattr(app_bundle, "in_bundle", lambda executable=None: True)
    assert update_check._detect_install_method() == "uv"
    assert update_check.install_python() == str(install / "bin" / "python")

    monkeypatch.setattr(app_bundle, "in_bundle", lambda executable=None: False)
    assert update_check._detect_install_method() is None  # a child that inherited the variable


def test_reexec_into_the_bundle_passes_the_install_on(tmp_path, monkeypatch):
    from ccswap import app_bundle

    execs = []
    monkeypatch.setenv(update_check.INSTALL_PREFIX_ENV, "")  # restored after: the code under test sets it
    monkeypatch.setattr(app_bundle, "reexec_reason", lambda: None)
    monkeypatch.setattr(app_bundle, "build", lambda root: tmp_path / "python")
    monkeypatch.setattr(app_bundle, "interpreter_error", lambda python: None)
    monkeypatch.setattr(app_bundle.os, "execv", lambda *a: execs.append(a))
    app_bundle.maybe_reexec(tmp_path, ["menubar"])
    assert execs and update_check.os.environ[update_check.INSTALL_PREFIX_ENV] == sys.prefix


class _Exited(BaseException):
    pass


@pytest.fixture
def exits(monkeypatch):
    calls = []
    monkeypatch.setattr(mc.logging, "shutdown", lambda: None)
    def _exit(code):  # raise like the real one: nothing after it may run
        calls.append(("exit", code))
        raise _Exited

    monkeypatch.setattr(mc.os, "_exit", _exit)
    monkeypatch.setattr(mc.subprocess, "Popen", lambda argv, **kw: calls.append(("spawn", argv, kw)))
    return calls


def test_relaunch_under_launchd_exits_for_keepalive_without_spawning(exits, monkeypatch):
    monkeypatch.setenv("XPC_SERVICE_NAME", "com.ccswap.menubar")
    with pytest.raises(_Exited):
        mc.relaunch("python", ["menubar"])
    assert exits == [("exit", mc.RELAUNCH_EXIT)] and mc.RELAUNCH_EXIT != 0  # no spawn


def test_relaunch_from_a_terminal_spawns_a_new_process_then_exits(exits, monkeypatch):
    monkeypatch.delenv("XPC_SERVICE_NAME", raising=False)
    with pytest.raises(_Exited):
        mc.relaunch("python", ["menubar", "--classic"])
    (kind, argv, kw), done = exits
    assert (kind, argv) == ("spawn", ["python", "-P", "-m", "ccswap", "menubar", "--classic"])
    assert kw["start_new_session"] and kw["env"][mc.RELAUNCH_ENV] == "1"
    assert done == ("exit", 0)
