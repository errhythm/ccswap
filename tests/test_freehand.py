"""Freehand switching never uses real accounts or browser sign-in."""

from __future__ import annotations

import copy
import json
import sys
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from ccswap import cli, freehand


def accounts():
    return {
        "active": "one",
        "accounts": {
            name: {"subject": name, "email": f"{name}@example.org", "plan_usage": True,
                   "refresh_token": "not-a-credential", "private": "not-for-display"}
            for name in ("one", "two")
        },
        "other": {"private": "not-for-display"},
    }


class Store:
    def __init__(self):
        self.data = accounts()
        self.locked = False
        self.writes = 0

    def load(self):
        return copy.deepcopy(self.data)

    @contextmanager
    def _locked(self):
        self.locked = True
        try:
            yield
        finally:
            self.locked = False

    def save(self, data):
        assert self.locked
        self.data = data
        self.writes += 1


@pytest.fixture
def store(monkeypatch):
    test_store = Store()
    monkeypatch.setattr(freehand, "_store", lambda: test_store)
    return test_store


def run(*argv, rc=0):
    with pytest.raises(SystemExit) as exc:
        cli._main(["freehand", *argv])
    assert exc.value.code == rc


def test_list_and_status_show_only_metadata(store, capsys):
    run("list", "--json")
    result = json.loads(capsys.readouterr().out)
    assert result == {"provider": "freehand", "schemaVersion": 1, "activeAccountNumber": 1, "accounts": [
        {"number": 1, "email": "one@example.org", "active": True, "status": "ready"},
        {"number": 2, "email": "two@example.org", "active": False, "status": "ready"},
    ]}
    run("status")
    assert capsys.readouterr().out == "Active: 1. one@example.org (ready)\n"
    store.data = {"accounts": {}, "active": None}
    run("list")
    assert "ccswap freehand login" in capsys.readouterr().out
    run("status", "--json")
    assert json.loads(capsys.readouterr().out)["activeAccountNumber"] is None
    assert store.writes == 0


@pytest.mark.parametrize("target", ["2", "TWO@example.org"])
def test_switch_is_explicit_idempotent_and_changes_only_the_selection(store, target, capsys):
    run("switch", target, "--yes", "--json")
    assert json.loads(capsys.readouterr().out) == {
        "provider": "freehand", "schemaVersion": 1, "activeAccountNumber": 2,
        "email": "two@example.org", "switched": True,
    }
    assert store.data == {**accounts(), "active": "two"}
    run("switch", target, "--yes", "--json")
    assert not json.loads(capsys.readouterr().out)["switched"]
    assert store.writes == 1


def test_account_numbers_do_not_change_on_logout(store, capsys):
    del store.data["accounts"]["one"]["refresh_token"]
    run("list")
    assert "1. one@example.org (signed out)\n  2. two@example.org (ready)" in capsys.readouterr().out
    run("switch", "2", "--yes")
    assert store.data["active"] == "two"


@pytest.mark.parametrize("target", ["3", "0", "one@", "two@example.org", "2"])
def test_refuse_missing_ambiguous_and_unusable_accounts(store, target, capsys):
    store.data["accounts"]["one"]["email"] = "two@example.org"
    store.data["accounts"]["two"]["plan_usage"] = False
    run("switch", target, "--yes", "--json", rc=1)
    assert json.loads(capsys.readouterr().out)["error"]["type"] == "FreehandError"
    store.data["accounts"]["two"].pop("refresh_token")
    run("switch", "2", "--yes", rc=1)
    assert "signed out" in capsys.readouterr().err
    assert store.writes == 0


def test_no_unconfirmed_profile_changes(store, monkeypatch, capsys):
    run("switch", "2", "--json", rc=2)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    run("switch", "2", rc=1)
    assert "--yes" in capsys.readouterr().err
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdin, "readline", lambda: "\n")
    run("switch", "2", rc=1)
    warning = capsys.readouterr().err
    assert "conversation history" in warning and "two@example.org" in warning
    assert store.writes == 0


def test_concurrent_changes_during_confirmation(store, monkeypatch):
    def during_prompt(_):
        assert not store.locked
        store.data["other"]["concurrent"] = True

    monkeypatch.setattr(freehand, "_confirm", during_prompt)
    run("switch", "2")
    assert store.data["other"]["concurrent"]
    monkeypatch.setattr(freehand, "_confirm", lambda _: store.data.update(active=None))
    run("switch", "1", rc=1)
    assert store.writes == 1 and store.data["active"] is None


def test_recheck_target_after_prompt(store, monkeypatch):
    def replace_target(_):
        records = store.data["accounts"]
        records["other"] = dict(records.pop("two"), subject="other")

    monkeypatch.setattr(freehand, "_confirm", replace_target)
    run("switch", "2", rc=1)
    assert store.writes == 0


def test_login_uses_freehands_own_browser_flow(store, monkeypatch):
    calls = []
    fake_cli = SimpleNamespace(main=lambda args: calls.append(args) or 1)
    monkeypatch.setitem(sys.modules, "freehand", SimpleNamespace(cli=fake_cli))
    run("login", "--no-browser", "--yes", rc=1)
    assert calls == [["login", "--new-account", "--no-browser"]]
    assert store.writes == 0


def test_missing_extra_is_actionable(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "freehand", None)
    run("list", rc=1)
    assert "ccswap[freehand]" in capsys.readouterr().err


def test_bad_store_does_not_leak_contents(store, capsys, monkeypatch):
    def broken():
        raise ValueError("not-for-display")

    monkeypatch.setattr(store, "load", broken)
    run("list", "--json", rc=1)
    out, err = capsys.readouterr()
    assert "not-for-display" not in out + err
    assert "error" in json.loads(out)


def test_native_store_round_trip(tmp_path, monkeypatch):
    auth = pytest.importorskip("freehand.runtime.auth")
    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path / "profile"))
    native = auth.Store()
    native.save(accounts())
    run("switch", "2", "--yes")
    assert auth.Store().load() == {**accounts(), "active": "two"}
    run("switch", "1", "--yes")
    assert auth.Store().load() == accounts()


def test_same_open_conversation_uses_new_account_on_next_request(tmp_path, monkeypatch):
    """Use stock Freehand's actual loop. Substitute only the final network call."""
    auth = pytest.importorskip("freehand.runtime.auth")
    from freehand import session
    from freehand.runtime.agent import Agent

    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path / "profile"))
    data = accounts()
    for subject, record in data["accounts"].items():
        record.update(access_token=subject, expires_at=4102444800)
    auth.Store().save(data)
    directory = session.create(tmp_path, interactive=True, project=False, overrides={
        "auth": "chatgpt", "api_base": "http://127.0.0.1:1", "request_max_retries": 0, "stream_max_retries": 0,
    })
    agent = Agent(directory)
    requests = []

    def offline_send(provider, request, identity, kind):
        requests.append((identity, kind, json.dumps(provider.body(request, plan=True)["input"])))
        return {"id": "offline", "status": "completed", "output": [
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Noted."}]}
        ]}

    monkeypatch.setattr(type(agent.provider), "send", offline_send)
    agent.start()
    assert agent.submit("Remember blue.")[0] == "replied"
    before = (directory / "transcript.json").read_bytes()
    run("switch", "2", "--yes")
    assert (directory / "transcript.json").read_bytes() == before
    assert agent.submit("Which color?")[0] == "replied"
    assert [(who, kind) for who, kind, _ in requests] == [("one", "chatgpt"), ("two", "chatgpt")]
    assert all(text in requests[1][2] for text in ("Remember blue.", "Noted.", "Which color?"))
