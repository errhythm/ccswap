"""One machine keeps the logins, the others borrow. No network, no real sign-in."""
from __future__ import annotations

import base64
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from ccswap import cli, keeper, keeper_files, keeper_t3, launch_agent
from ccswap.codex_usage import CodexUsageError
from ccswap.keeper import KeeperError

# serve_forever() looks for shutdown() every 0.5 s by default.
FAST_STOP = {"poll_interval": 0.01}

DAY = 86400


def _jwt(left: float, tag: str = "") -> str:
    def part(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    return f"{part({})}.{part({'exp': time.time() + left, 'tag': tag})}.sig"


def _codex_login(left=9 * DAY, tag="a"):
    return {"auth_mode": "chatgpt", "OPENAI_API_KEY": None, "last_refresh": "x", "tokens": {
        "id_token": "i", "access_token": _jwt(left, tag), "refresh_token": f"REFRESH-{tag}", "account_id": tag}}


def _grok_login(left=5 * 3600):
    return {"https://issuer::client": {"key": _jwt(left), "refresh_token": "REFRESH-g", "email": "g@x.io"}}


def _keep(provider, name, document):
    path = keeper._credential_path(provider, name)
    keeper._write_json(path, document)
    return path


@pytest.fixture
def on(tmp_path, monkeypatch):
    """``on("mini")`` makes this process act as that machine."""
    for name in ("CODEX_HOME", "GROK_HOME", "CLAUDE_CONFIG_DIR", "CLAUDE_SECURESTORAGE_CONFIG_DIR",
                 "XDG_DATA_HOME"):
        monkeypatch.delenv(name, raising=False)

    def switch(name):
        home = tmp_path / name
        home.mkdir(exist_ok=True)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))
        monkeypatch.setattr("pathlib.Path.home", lambda: home)  # conftest pins it
        return home

    switch("mini")
    return switch


@pytest.fixture
def usage(monkeypatch):
    """Percent used per Codex account id; counts the reads."""
    values, calls = {}, []

    def fetch(auth):
        tag = auth["tokens"]["account_id"]
        calls.append(tag)
        if tag not in values:
            raise CodexUsageError("offline")
        return {"five_hour": {"pct": 1.0}, "weekly": {"pct": values[tag]}}

    monkeypatch.setattr(keeper, "fetch_codex_usage", fetch)
    values["calls"] = calls
    return values


@pytest.fixture
def renewals(monkeypatch):
    spent = []

    def refresh(auth):
        spent.append(auth["tokens"]["refresh_token"])
        return _codex_login(10 * DAY, "renewed")

    monkeypatch.setattr(keeper, "refresh_codex_auth", refresh)
    return spent


@pytest.fixture
def ssh(on, monkeypatch):
    """SSH that runs the real CLI as the machine named by the host."""
    here = {"name": "laptop"}

    def call(host, words, stdin=""):
        import io

        out = io.StringIO()
        on(host)
        with monkeypatch.context() as m:
            m.setattr(sys, "stdout", out)
            m.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin.encode())))
            try:
                cli._keeper_command(words)
            except SystemExit as exc:
                code = exc.code
        on(here["name"])
        if code:
            raise KeeperError("keeper: refused")
        return json.loads(out.getvalue())

    monkeypatch.setattr(keeper, "call_keeper", call)
    monkeypatch.setattr(keeper_files, "call_keeper", call)
    monkeypatch.setattr(keeper_t3, "call_keeper", call)

    def use(name):
        here["name"] = name
        return on(name)

    return use


# --- leases ---------------------------------------------------------------


@pytest.mark.parametrize("provider,document", [("codex", _codex_login()), ("grok", _grok_login())])
def test_a_lease_leaves_the_refresh_token_on_the_keeper(on, provider, document):
    path = _keep(provider, "work", document)
    got = keeper.lease(provider)
    assert "REFRESH" not in json.dumps(got)
    assert got["account"] == "work"
    assert json.loads(path.read_text()) == document
    if provider == "codex":
        assert got["login"]["tokens"]["refresh_token"] == ""  # Codex needs the field


def test_a_lease_never_carries_a_paid_api_key(on):
    _keep("codex", "work", {**_codex_login(), "OPENAI_API_KEY": "sk-paid"})
    assert "sk-paid" not in json.dumps(keeper.lease("codex"))


def test_only_a_login_close_to_expiry_is_renewed_and_the_rotation_is_saved(on, renewals):
    _keep("codex", "fresh", _codex_login(9 * DAY, "fresh"))
    old = _keep("codex", "old", _codex_login(DAY, "old"))
    assert keeper.renew_all() == (["codex/old"], [])
    assert renewals == ["REFRESH-old"]
    assert json.loads(old.read_text())["tokens"]["refresh_token"] == "REFRESH-renewed"
    assert keeper.renew_all() == ([], [])


def test_a_failed_renewal_lends_a_live_token_and_refuses_a_spent_one(on, monkeypatch):
    def refuse(auth):
        raise CodexUsageError("invalid_grant")

    monkeypatch.setattr(keeper, "refresh_codex_auth", refuse)
    path = _keep("codex", "work", _codex_login(DAY))
    assert keeper.lease("codex")["account"] == "work"
    keeper._write_json(path, _codex_login(60))
    with pytest.raises(KeeperError, match="invalid_grant"):
        keeper.lease("codex")


def test_grok_renews_its_own_login_without_api_keys(on, monkeypatch):
    path = _keep("grok", "work", _grok_login(3600))
    monkeypatch.setenv("XAI_API_KEY", "xai-paid")
    seen = {}

    def run(argv, **kwargs):
        seen.update(kwargs["env"], argv=argv)
        path.write_text(json.dumps(_grok_login(6 * 3600)))
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(keeper.subprocess, "run", run)
    assert keeper.renew("grok", "work")
    assert seen["GROK_HOME"] == str(path.parent)
    assert int(seen["GROK_AUTH_EARLY_INVALIDATION_SECS"]) > 6 * 3600
    assert "XAI_API_KEY" not in seen


def test_grok_that_did_not_renew_is_reported(on, monkeypatch):
    _keep("grok", "work", _grok_login(3600))
    monkeypatch.setattr(keeper.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 1))
    assert keeper.renew_all() == ([], ["grok/work did not renew"])


# --- choosing an account --------------------------------------------------


def test_choice_stays_put_until_nearly_full_then_takes_the_emptiest(on, usage):
    for tag, pct in (("a", 79.0), ("b", 20.0), ("c", 90.0)):
        _keep("codex", tag, _codex_login(tag=tag))
        usage[tag] = pct
    assert keeper.choose("codex") == "b"
    assert keeper.choose("codex", current="a") == "a"
    assert keeper.choose("codex", current="a", prefer="b") == "b"
    assert keeper.choose("codex", current="c", prefer="gone") == "b"
    assert usage["calls"] == ["a", "b", "c"]  # one read each, then the cache


def test_unknown_usage_does_not_move_a_borrower(on, usage):
    for tag in ("a", "b"):
        _keep("codex", tag, _codex_login(tag=tag))
    usage["a"] = 10.0
    assert keeper.choose("codex", current="b") == "b"


# --- signing in -----------------------------------------------------------


def _sign_in_as(monkeypatch, provider, document, code=0):
    seen = {}

    def run(argv, env, cwd):
        seen.update(argv=argv, env=env)
        if document is not None:
            path = Path(cwd) / keeper._CREDENTIAL
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(document))
        return subprocess.CompletedProcess(argv, code)

    monkeypatch.setattr(keeper.subprocess, "run", run)
    return seen


@pytest.mark.parametrize("provider,document,variable", [
    ("codex", _codex_login(), "CODEX_HOME"),
    ("grok", _grok_login(), "GROK_HOME"),
])
def test_login_runs_the_provider_in_a_scratch_home(on, monkeypatch, provider, document, variable):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-paid")
    seen = _sign_in_as(monkeypatch, provider, document)
    keeper.login(provider, "work")
    path = keeper._credential_path(provider, "work")
    assert json.loads(path.read_text()) == document
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert "OPENAI_API_KEY" not in seen["env"]
    assert not Path(seen["env"][variable]).exists()


@pytest.mark.parametrize("document,code", [(_codex_login(tag="new"), 1), (None, 0)])
def test_a_failed_login_keeps_the_saved_one(on, monkeypatch, document, code):
    saved = _codex_login()
    path = _keep("codex", "work", saved)
    _sign_in_as(monkeypatch, "codex", document, code)
    with pytest.raises(KeeperError):
        keeper.login("codex", "work")
    assert json.loads(path.read_text()) == saved


def test_remove(on):
    path = _keep("codex", "work", _codex_login())
    keeper.remove("codex", "work")
    assert not path.parent.exists()
    with pytest.raises(KeeperError):
        keeper.remove("codex", "work")


@pytest.mark.parametrize("bad", ["../x", "a b", "-x", "a;id", "a\n", "", "A"])
def test_account_names_cannot_escape_the_store_or_the_shell(on, bad):
    with pytest.raises(KeeperError):
        keeper._credential_path("codex", bad)
    with pytest.raises(KeeperError):
        keeper.connect("mini", ["codex"], {"codex": bad}, [])


# --- borrowing ------------------------------------------------------------


def test_sync_borrows_then_follows_the_keepers_renewal(ssh, on, renewals):
    kept = _keep("codex", "work", _codex_login(6 * DAY))
    laptop = ssh("laptop")
    keeper.connect("mini", ["codex"], {}, [])
    assert keeper.sync() == (["codex: work installed"], [])
    assert keeper.sync() == (["codex: work already current"], [])
    auth = laptop / ".codex/auth.json"
    first = auth.read_text()
    assert "REFRESH" not in first
    on("mini")
    keeper._write_json(kept, _codex_login(DAY))
    on("laptop")
    assert keeper.sync() == (["codex: work installed"], [])
    assert auth.read_text() != first
    assert not list(auth.parent.glob("*.before-keeper-*"))  # a lease is not worth keeping


def test_sync_leaves_this_machines_own_login_until_told_to_replace_it(ssh):
    _keep("codex", "work", _codex_login())
    auth = ssh("laptop") / ".codex/auth.json"
    mine = json.dumps(_codex_login(tag="mine"))
    auth.parent.mkdir()
    auth.write_text(mine)
    keeper.connect("mini", ["codex"], {}, [])
    done, problems = keeper.sync()
    assert not done and "--replace" in problems[0]
    assert auth.read_text() == mine
    assert keeper.sync(replace=True)[1] == []
    assert [p.read_text() for p in auth.parent.glob("*.before-keeper-*")] == [mine]
    # A later sign-in here is this machine's own again.
    auth.write_text(mine)
    assert keeper.sync()[0] == []
    assert auth.read_text() == mine


def test_an_unreadable_login_is_not_overwritten(ssh):
    _keep("codex", "work", _codex_login())
    auth = ssh("laptop") / ".codex/auth.json"
    auth.parent.mkdir()
    auth.write_text("{half")
    keeper.connect("mini", ["codex"], {}, [])
    assert "unreadable" in keeper.sync()[1][0]
    assert auth.read_text() == "{half"


def test_one_failing_provider_does_not_stop_the_others(ssh):
    _keep("codex", "work", _codex_login())
    ssh("laptop")
    keeper.connect("mini", ["grok", "codex"], {}, [])
    done, problems = keeper.sync()
    assert done == ["codex: work installed"] and problems[0].startswith("grok: ")


def test_reconnecting_remembers_what_was_borrowed(ssh):
    _keep("codex", "work", _codex_login())
    ssh("laptop")
    keeper.connect("mini", ["codex"], {}, [])
    keeper.sync()
    keeper.connect("mini", ["codex"], {"codex": "work"}, [])
    assert keeper.sync() == (["codex: work already current"], [])


def test_the_ssh_command_quotes_nothing_it_did_not_check(on, monkeypatch):
    seen = {}

    def run(argv, **kwargs):
        seen["argv"] = argv
        return subprocess.CompletedProcess(argv, 1, "", "banner\nError: no codex account\n")

    monkeypatch.setattr(keeper.subprocess, "run", run)
    with pytest.raises(KeeperError, match="keeper: Error: no codex account"):
        keeper._fetch("mini", "codex", {"account": "work", "prefer": "home"})
    assert seen["argv"][-2] == "mini"
    assert seen["argv"][-1].endswith("ccswap keeper lease codex --current work --prefer home")
    with pytest.raises(KeeperError):
        keeper._fetch("mini", "codex", {"account": "$(id)"})
    for host in ("-oProxyCommand=id", "a b", ""):
        with pytest.raises(KeeperError):
            keeper.connect(host, ["codex"], {}, [])


# --- shared files ---------------------------------------------------------

CLAUDE_MD = ".claude/CLAUDE.md"


def _share(ssh, name, text=None, path=CLAUDE_MD):
    home = ssh(name)
    if text is not None:
        (home / path).parent.mkdir(exist_ok=True)
        (home / path).write_bytes(text.encode())
    keeper.connect("mini", [], {}, [path])
    return home / path


def test_an_edit_on_any_machine_reaches_the_others(ssh):
    mac = _share(ssh, "mac", "one\r\n")
    assert keeper_files.sync_files() == ([f"{CLAUDE_MD}: shared with the keeper"], [])
    laptop = _share(ssh, "laptop")
    assert keeper_files.sync_files() == ([f"{CLAUDE_MD}: updated from the keeper"], [])
    assert laptop.read_bytes() == b"one\r\n"
    laptop.write_text("two")
    keeper_files.sync_files()
    ssh("mac")
    keeper_files.sync_files()
    assert mac.read_text() == "two"
    assert keeper_files.sync_files() == ([], [])


@pytest.mark.parametrize("use,winner", [("mine", "laptop"), ("keeper", "mac")])
def test_edits_on_both_sides_wait_for_a_choice(ssh, use, winner):
    _share(ssh, "mac", "mac")
    keeper_files.sync_files()
    laptop = _share(ssh, "laptop", "laptop")
    done, problems = keeper_files.sync_files()
    assert not done and "changed both here and on the keeper" in problems[0]
    assert laptop.read_text() == "laptop"
    assert keeper_files.sync_files(use)[1] == []
    assert laptop.read_text() == winner
    copies = [p.read_text() for p in laptop.parent.glob("*.before-keeper-*")]
    assert copies == ([] if use == "mine" else ["laptop"])
    mini = ssh("mini")
    kept = keeper.keeper_root() / "files" / CLAUDE_MD
    assert kept.read_text() == winner and mini in kept.parents
    ssh("laptop")
    assert keeper_files.sync_files() == ([], [])


def test_a_file_edited_during_the_sync_is_left_alone(ssh, monkeypatch):
    _share(ssh, "mac", "new")
    keeper_files.sync_files()
    laptop = _share(ssh, "laptop")
    call = keeper_files.call_keeper

    def slow(*args):
        answer = call(*args)
        laptop.parent.mkdir(exist_ok=True)
        laptop.write_text("typed meanwhile")
        return answer

    monkeypatch.setattr(keeper_files, "call_keeper", slow)
    assert "changed during the sync" in keeper_files.sync_files()[1][0]
    assert laptop.read_text() == "typed meanwhile"


@pytest.mark.skipif(os.name != "posix", reason="symlinks and modes")
def test_a_linked_file_stays_a_link_and_keeps_its_mode(ssh):
    _share(ssh, "mac", "new")
    keeper_files.sync_files()
    laptop = _share(ssh, "laptop", "old")
    real = laptop.parent / "real.md"
    laptop.rename(real)
    real.chmod(0o644)
    laptop.symlink_to(real)
    keeper_files.sync_files("keeper")
    assert laptop.is_symlink() and real.read_text() == "new"
    assert stat.S_IMODE(real.stat().st_mode) == 0o644


@pytest.mark.parametrize("bad", [".zshrc", "../x.md", "/etc/x.md", ".claude/../../x.md", "a b.md", "x.md\n", ""])
def test_only_markdown_under_home_can_be_shared(on, bad):
    with pytest.raises(KeeperError):
        keeper_files.check_path(bad)
    with pytest.raises(KeeperError):
        keeper_files.exchange({bad: {"text": "x"}})


def test_a_shared_file_can_be_named_as_the_shell_expands_it(on):
    home = on("mac")
    for typed in (str(home / CLAUDE_MD), f"~/{CLAUDE_MD}", CLAUDE_MD):
        assert keeper_files.from_argument(typed) == CLAUDE_MD
    with pytest.raises(KeeperError):
        keeper_files.from_argument("/etc/x.md")


# --- the command and the service ------------------------------------------


def _cli(*argv):
    with pytest.raises(SystemExit) as exc:
        cli._keeper_command(list(argv))
    return exc.value.code


def test_the_command_connects_syncs_and_reports(ssh, capsys):
    _keep("codex", "work", _codex_login())
    ssh("laptop")
    assert _cli("connect", "mini", "codex", "--prefer", "codex=work", "--files") == 0
    assert list(keeper.client_config()["files"]) == list(keeper_files.DEFAULT_FILES)
    assert _cli("sync") == 0
    assert "codex: work installed" in capsys.readouterr().out
    assert _cli("connect", "mini") == 1
    assert _cli("connect", "mini", "nope") == 1
    assert _cli("connect", "mini", "codex", "--prefer", "grok=work") == 1


@pytest.mark.parametrize("provider", ["claude", "agy"])
@pytest.mark.parametrize("args", [("login", "{}", "work"), ("lease", "{}"), ("connect", "mini", "{}")])
def test_claude_and_antigravity_logins_are_never_kept_or_lent(on, monkeypatch, provider, args):
    monkeypatch.setattr(keeper.subprocess, "run", lambda *a, **k: pytest.fail("started a sign-in"))
    assert _cli(*(arg.format(provider) for arg in args)) != 0
    assert keeper.client_config() is None and not keeper.keeper_root().exists()


def test_a_lease_is_not_printed_to_a_terminal(on, monkeypatch, capsys):
    login = _codex_login()
    _keep("codex", "work", login)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    assert _cli("lease", "codex") == 1
    captured = capsys.readouterr()
    assert login["tokens"]["access_token"] not in captured.out + captured.err


def test_the_service_pass_survives_an_unreachable_keeper(ssh, monkeypatch):
    ssh("laptop")
    keeper.connect("mini", ["codex"], {}, [CLAUDE_MD])

    def down(*args):
        raise KeeperError("could not reach the keeper")

    monkeypatch.setattr(keeper, "call_keeper", down)
    monkeypatch.setattr(keeper_files, "call_keeper", down)
    done, problems = keeper.run_once()
    assert done == [] and len(problems) == 2


def test_the_service_runs_the_loop_with_this_shells_homes(tmp_path):
    import plistlib

    plist = plistlib.loads(launch_agent.build_plist(
        ["/x/ccswap"], label=launch_agent.KEEPER_LABEL, home=tmp_path,
        env={"CODEX_HOME": "/x/codex", "GROK_HOME": "/x/grok", "OPENAI_API_KEY": "sk-paid"}))
    assert plist["ProgramArguments"] == ["/x/ccswap", "keeper", "run"]
    assert plist["EnvironmentVariables"]["CODEX_HOME"] == "/x/codex"
    assert plist["EnvironmentVariables"]["GROK_HOME"] == "/x/grok"
    assert "OPENAI_API_KEY" not in plist["EnvironmentVariables"]


@pytest.mark.parametrize("readd", [False, True])
def test_borrowed_login_preserves_renewable_slot(on, readd):
    from ccswap.codex import CodexAccountSwitcher
    from tests.test_codex import _auth, _write_live

    instance = CodexAccountSwitcher()
    home = instance.codex_home
    home.mkdir(parents=True, exist_ok=True)
    saved = _auth("one@example.com", "a")
    for login in (saved, _auth("two@example.com", "b")):
        _write_live(home, login)
        instance.add_account(assume_yes=True)
    instance.switch_to("1", json_output=True)
    keeper.connect("local", ["codex"], {}, [])
    kept = _codex_login(tag="a")
    kept["tokens"]["id_token"] = saved["tokens"]["id_token"]
    keeper._write_json(keeper._credential_path("codex", "a"), kept)
    assert keeper.sync(replace=True)[1] == []
    assert json.loads((home / "auth.json").read_text())["tokens"]["refresh_token"] == ""
    if readd:
        instance.add_account(assume_yes=True)
        assert instance._read_account_auth("1") == saved
    instance.switch_to("2", json_output=True)
    assert instance._read_account_auth("1") == saved
    instance.switch_to("1", json_output=True)
    assert json.loads((home / "auth.json").read_text()) == saved


@pytest.mark.real_codex_daemon
def test_codex_sync_retries_blocked_reload_then_leaves_server_alone(on, monkeypatch):
    from ccswap import codex_daemon as daemon

    _keep("codex", "work", _codex_login())
    keeper.connect("local", ["codex"], {}, [])
    home = keeper._target("codex").parent
    socket = daemon._control_socket(home)
    socket.parent.mkdir(parents=True)
    socket.touch()
    attempts = []

    def restart(path):
        attempts.append(path)
        return daemon.SKIPPED_SESSIONS if len(attempts) == 1 else daemon.RESTARTED

    monkeypatch.setattr(daemon, "_check_and_restart", restart)
    monkeypatch.setattr(daemon, "daemon_pid", lambda path: 123)
    monkeypatch.setattr(daemon, "sessions_running", lambda: False)
    assert keeper.sync()[1] == []
    assert daemon.read_pending(keeper.paths.get_backup_root(), home)
    assert keeper.sync()[1] == []
    assert daemon.read_pending(keeper.paths.get_backup_root(), home) is None
    assert keeper.sync()[1] == []
    assert attempts == [home, home]


def test_dead_current_account_falls_back(on, usage, monkeypatch):
    def refuse(auth):
        raise CodexUsageError("invalid_grant")

    monkeypatch.setattr(keeper, "refresh_codex_auth", refuse)
    _keep("codex", "a", _codex_login(-1))
    _keep("codex", "b", _codex_login(tag="b"))
    usage.update(a=0, b=1)
    assert keeper.lease("codex", current="a")["account"] == "b"


@pytest.mark.parametrize("use", ["mine", "theirs"])
def test_file_choice_applies_only_to_conflicts(ssh, use):
    names = ["CLAUDE.md", "AGENTS.md", "LOCAL.md"]
    mac = ssh("mac")
    keeper.connect("mini", [], {}, names)
    for name in names:
        (mac / name).write_text("base")
    keeper_files.sync_files()
    laptop = ssh("laptop")
    keeper.connect("mini", [], {}, names)
    keeper_files.sync_files()
    ssh("mac")
    for name in names[:2]:
        (mac / name).write_text("mac")
    keeper_files.sync_files()
    ssh("laptop")
    for name in (names[0], names[2]):
        (laptop / name).write_text("laptop")
    with pytest.raises(SystemExit) as result:
        cli._keeper_command(["sync", "--use", use])
    assert result.value.code == 0
    ssh("mini")
    for name, wanted in zip(names, ["laptop" if use == "mine" else "mac", "mac", "laptop"]):
        assert (keeper.keeper_root() / "files" / name).read_text() == wanted
        assert (laptop / name).read_text() == wanted


@pytest.mark.skipif(os.name == "nt", reason="SIGTERM terminates immediately on Windows")
@pytest.mark.parametrize("args", [["lease", "codex"], ["run"]])
def test_keeper_sigterm_saves_inflight_rotation(on, args):
    import http.server
    import signal
    from threading import Event, Thread

    path = _keep("codex", "work", _codex_login(DAY))
    received, release = Event(), Event()

    class Token(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            received.set()
            release.wait(10)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"access_token": _jwt(10 * DAY),
                                         "refresh_token": "successor"}).encode())

    with http.server.HTTPServer(("127.0.0.1", 0), Token) as server:
        thread = Thread(target=server.serve_forever, kwargs=FAST_STOP, daemon=True)
        thread.start()
        script = """
import functools, sys
from ccswap import keeper, cli
keeper.refresh_codex_auth = functools.partial(keeper.refresh_codex_auth, refresh_url=sys.argv[1])
cli._keeper_command(sys.argv[2:])
"""
        url = f"http://127.0.0.1:{server.server_port}/token"
        env = {**os.environ, "PYTHONPATH": str(Path(keeper.__file__).resolve().parents[1])}
        with subprocess.Popen([sys.executable, "-c", script, url, *args], env=env, stdout=subprocess.PIPE) as child:
            try:
                assert received.wait(10)
                child.send_signal(signal.SIGTERM)
                release.set()
                child.wait(timeout=10)
                assert json.loads(path.read_text())["tokens"]["refresh_token"] == "successor"
                assert child.returncode == 143
            finally:
                release.set()
                child.kill()
                server.shutdown()
                thread.join()


# --- T3 Code favorites ----------------------------------------------------


def _t3_settings(home: Path, favorites, **extra) -> Path:
    path = home / ".t3" / "userdata" / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"environmentName": home.name, **extra}
    if favorites is not None:
        payload["favorites"] = favorites
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def _fav(provider: str, model: str) -> dict[str, str]:
    return {"provider": provider, "model": model}


def test_t3_favorites_union_on_first_sync_then_propagate_stars_and_unstars(ssh):
    mac = ssh("mac")
    mac_settings = _t3_settings(mac, [_fav("codex", "gpt-6.3-astra"), _fav("claudeAgent", "claude-opus-5-6")])
    keeper.connect("mini", [], {}, [], t3_favorites=True)
    assert keeper_t3.sync_t3_favorites() == (["t3 favorites: shared with the keeper (2 models)"], [])

    laptop = ssh("laptop")
    laptop_settings = _t3_settings(laptop, [_fav("cursor", "grok-5-beta")], idleCompaction="onReturn")
    keeper.connect("mini", [], {}, [], t3_favorites=True)
    done, problems = keeper_t3.sync_t3_favorites()
    assert problems == []
    assert done == ["t3 favorites: updated from the keeper (3 models)"]
    laptop_doc = json.loads(laptop_settings.read_text())
    assert laptop_doc["idleCompaction"] == "onReturn"
    assert laptop_doc["favorites"] == [
        _fav("codex", "gpt-6.3-astra"),
        _fav("claudeAgent", "claude-opus-5-6"),
        _fav("cursor", "grok-5-beta"),
    ]

    # Pulling back on mac delivers laptop's favorite without losing mac's.
    ssh("mac")
    assert keeper_t3.sync_t3_favorites()[1] == []
    assert json.loads(mac_settings.read_text())["favorites"] == laptop_doc["favorites"]

    # Concurrent star on mac and star on laptop merge cleanly.
    _t3_settings(mac, laptop_doc["favorites"] + [_fav("antigravity", "gemini-4-neon")])
    assert keeper_t3.sync_t3_favorites()[1] == []
    ssh("laptop")
    _t3_settings(laptop, laptop_doc["favorites"] + [_fav("opencode", "reef/re")])
    assert keeper_t3.sync_t3_favorites()[1] == []
    expected = laptop_doc["favorites"] + [_fav("antigravity", "gemini-4-neon"), _fav("opencode", "reef/re")]
    assert json.loads(laptop_settings.read_text())["favorites"] == expected

    # Unstarring on laptop removes the model on mac too.
    _t3_settings(laptop, [x for x in expected if x["model"] != "grok-5-beta"])
    assert keeper_t3.sync_t3_favorites()[1] == []
    ssh("mac")
    assert keeper_t3.sync_t3_favorites()[1] == []
    assert _fav("cursor", "grok-5-beta") not in json.loads(mac_settings.read_text())["favorites"]
    assert _fav("opencode", "reef/re") in json.loads(mac_settings.read_text())["favorites"]


def test_t3_favorites_offline_machine_catches_up_without_reverting_newer_changes(ssh):
    mac = ssh("mac")
    _t3_settings(mac, [_fav("codex", "gpt-6.3-astra"), _fav("cursor", "grok-5-beta")])
    keeper.connect("mini", [], {}, [], t3_favorites=True)
    assert keeper_t3.sync_t3_favorites()[1] == []

    asleep = ssh("asleep")
    asleep_settings = _t3_settings(asleep, [])
    keeper.connect("mini", [], {}, [], t3_favorites=True)
    assert keeper_t3.sync_t3_favorites()[1] == []

    # While `asleep` is offline, mac unstars grok-5-beta and stars gemini-4-neon.
    ssh("mac")
    _t3_settings(mac, [_fav("codex", "gpt-6.3-astra"), _fav("antigravity", "gemini-4-neon")])
    assert keeper_t3.sync_t3_favorites()[1] == []

    # When `asleep` wakes up, it still matches its last base, so it adopts mac's state.
    ssh("asleep")
    assert keeper_t3.sync_t3_favorites()[1] == []
    assert json.loads(asleep_settings.read_text())["favorites"] == [
        _fav("codex", "gpt-6.3-astra"),
        _fav("antigravity", "gemini-4-neon"),
    ]


@pytest.mark.parametrize("use,wanted_model", [("mine", "laptop-only"), ("keeper", "mac-only")])
def test_t3_favorites_use_flag_overrides(ssh, use, wanted_model):
    mac = ssh("mac")
    _t3_settings(mac, [_fav("codex", "mac-only")])
    keeper.connect("mini", [], {}, [], t3_favorites=True)
    keeper_t3.sync_t3_favorites()

    laptop = ssh("laptop")
    laptop_settings = _t3_settings(laptop, [_fav("codex", "laptop-only")])
    keeper.connect("mini", [], {}, [], t3_favorites=True)
    assert keeper_t3.sync_t3_favorites(use)[1] == []
    assert json.loads(laptop_settings.read_text())["favorites"] == [_fav("codex", wanted_model)]


def test_t3_favorites_concurrent_edit_and_missing_settings(ssh, monkeypatch):
    mac = ssh("mac")
    _t3_settings(mac, [_fav("codex", "gpt-6.3-astra")])
    keeper.connect("mini", [], {}, [], t3_favorites=True)
    keeper_t3.sync_t3_favorites()

    # Missing T3 settings reports a problem cleanly without creating a file.
    missing = ssh("missing")
    keeper.connect("mini", [], {}, [], t3_favorites=True)
    done, problems = keeper_t3.sync_t3_favorites()
    assert done == [] and "not found" in problems[0]
    assert not (missing / ".t3" / "userdata" / "settings.json").exists()

    # Concurrent edit during SSH call aborts write without clobbering.
    laptop = ssh("laptop")
    laptop_settings = _t3_settings(laptop, [])
    keeper.connect("mini", [], {}, [], t3_favorites=True)
    real_call = keeper_t3.call_keeper

    def slow(*args):
        answer = real_call(*args)
        _t3_settings(laptop, [_fav("cursor", "typed-meanwhile")])
        return answer

    monkeypatch.setattr(keeper_t3, "call_keeper", slow)
    assert "changed during the sync" in keeper_t3.sync_t3_favorites()[1][0]
    assert json.loads(laptop_settings.read_text())["favorites"] == [_fav("cursor", "typed-meanwhile")]


def test_t3_favorites_cli_connect_sync_status_and_local_keeper(ssh, capsys):
    mini = ssh("mini")
    mini_settings = _t3_settings(mini, [_fav("codex", "gpt-6.3-astra")])
    assert _cli("connect", "local", "--t3-favorites") == 0
    assert _cli("sync") == 0
    assert "t3 favorites: shared with the keeper" in capsys.readouterr().out

    laptop = ssh("laptop")
    laptop_settings = _t3_settings(laptop, None)
    assert _cli("connect", "mini", "--t3-favorites") == 0
    assert _cli("sync") == 0
    out = capsys.readouterr().out
    assert "t3 favorites: updated from the keeper (1 model)" in out
    assert json.loads(laptop_settings.read_text())["favorites"] == [_fav("codex", "gpt-6.3-astra")]

    assert _cli("status") == 0
    assert "t3 favorites: 1 model" in capsys.readouterr().out
    # Local keeper also runs inside run_once().
    ssh("mini")
    _t3_settings(mini, [_fav("codex", "gpt-6.3-astra"), _fav("antigravity", "gemini-4-neon")])
    done, problems = keeper.run_once()
    assert problems == [] and any("t3 favorites" in line for line in done)
    assert len(json.loads(mini_settings.read_text())["favorites"]) == 2


@pytest.mark.parametrize("bad", ["nope", {"favorites": "nope"}, {"favorites": [{"provider": "", "model": "x"}]}, {"favorites": [{"provider": "codex"}]}])
def test_t3_favorites_rejects_malformed_payloads(on, bad):
    with pytest.raises(KeeperError):
        keeper_t3.exchange(bad)


@pytest.mark.skipif(os.name != "posix", reason="symlinks and modes")
def test_t3_favorites_preserves_symlink_and_mode(ssh):
    mac = ssh("mac")
    _t3_settings(mac, [_fav("codex", "gpt-6.3-astra")])
    keeper.connect("mini", [], {}, [], t3_favorites=True)
    keeper_t3.sync_t3_favorites()

    laptop = ssh("laptop")
    link = _t3_settings(laptop, [])
    real = link.parent / "real-settings.json"
    link.rename(real)
    real.chmod(0o600)
    link.symlink_to(real)
    keeper.connect("mini", [], {}, [], t3_favorites=True)
    assert keeper_t3.sync_t3_favorites()[1] == []
    assert link.is_symlink()
    assert stat.S_IMODE(real.stat().st_mode) == 0o600
    assert json.loads(real.read_text())["favorites"] == [_fav("codex", "gpt-6.3-astra")]

