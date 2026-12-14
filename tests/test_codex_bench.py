import json
import os
import subprocess
from unittest.mock import Mock

import pytest

from ccswap import cli, codex_bench, codex_gate
from ccswap.exceptions import SessionError


@pytest.fixture
def bench(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setattr(
        cli,
        "CodexAccountSwitcher",
        Mock(return_value=Mock(backup_dir=tmp_path, codex_home=tmp_path / "home")),
    )
    monkeypatch.setattr(codex_bench, "resolve_codex_binary", lambda env: ["codex"])
    gate = Mock(return_value=codex_gate.GateDecision(0, "ok"))
    monkeypatch.setattr(codex_gate, "check", gate)
    launch = Mock(
        return_value=subprocess.CompletedProcess(
            [], 0, "OK\n", "model: gpt-a\nreasoning effort: medium\n"
        )
    )
    monkeypatch.setattr(subprocess, "run", launch)

    def invoke(*args, code=0):
        with pytest.raises(SystemExit) as exc:
            cli._codex_command(
                ["bench", "--model", "gpt-a", "--effort", "medium", *args]
            )
        assert exc.value.code == code
        if code != 2:
            return json.loads(capsys.readouterr().out)

    return invoke, gate, launch


def test_only_checked_home_reaches_resolver_and_child(bench, tmp_path, monkeypatch):
    invoke, _, launch = bench
    resolver = Mock(return_value=["codex"])
    monkeypatch.setattr(codex_bench, "resolve_codex_binary", resolver)
    overrides = (
        "CODEX_ACCESS_TOKEN",
        "OPENAI_BASE_URL",
        "OPENAI_API_KEY",
        "CODEX_API_KEY",
    )
    for name in overrides:
        monkeypatch.setenv(name, "test-override")
    assert invoke()["passed"] == 1
    for env in (resolver.call_args.args[0], launch.call_args.kwargs["env"]):
        assert env["CODEX_HOME"] == str(tmp_path / "home")
        assert not set(overrides).intersection(env)
    assert all(os.environ[name] == "test-override" for name in overrides)


@pytest.mark.parametrize("completed", [0, 1])
def test_resolution_failure_preserves_report(bench, monkeypatch, completed):
    invoke, _, launch = bench
    resolver = Mock(
        side_effect=[["codex"]] * completed + [SessionError("private detail")]
    )
    monkeypatch.setattr(codex_bench, "resolve_codex_binary", resolver)
    report = invoke("--runs", "3", code=1)
    assert report["exit"] == 1
    assert report["passed"] == launch.call_count == completed
    assert report["results"][-1]["status"] == "unavailable"
    assert "private detail" not in json.dumps(report)


def test_batches(bench):
    invoke, gate, launch = bench
    report = invoke("--runs", "3", "--parallel", "2")
    assert report["passed"] == 3
    assert gate.call_count == 2
    assert len({call.kwargs["cwd"] for call in launch.call_args_list}) == 3
    argv = launch.call_args.args[0]
    assert "--ephemeral" in argv and "read-only" in argv
    assert argv[argv.index("--model") + 1] == "gpt-a"
    assert 'model_reasoning_effort="medium"' in argv


@pytest.mark.parametrize("code", [69, 75])
def test_guard_stops_next_batch(bench, code):
    invoke, gate, launch = bench
    gate.side_effect = [
        codex_gate.GateDecision(0, "ok"),
        codex_gate.GateDecision(code, "stop"),
    ]
    assert invoke("--runs", "3", code=code)["passed"] == 1
    assert launch.call_count == 1


@pytest.mark.parametrize(
    "status,reply",
    [
        ("timeout", subprocess.TimeoutExpired("codex", 90)),
        ("unavailable", FileNotFoundError()),
        ("unverified", subprocess.CompletedProcess([], 0, "OK", "private text")),
        (
            "drift",
            subprocess.CompletedProcess(
                [], 0, "OK", "model: gpt-b\nreasoning effort: low"
            ),
        ),
        ("failed", subprocess.CompletedProcess([], 1, "", "private text")),
        ("failed", subprocess.CompletedProcess([], 0, "wrong reply", "private text")),
    ],
)
def test_failure_stops_run_without_transcript(bench, status, reply):
    invoke, _, launch = bench
    launch.side_effect = [reply]
    report = invoke("--runs", "2", code=1)
    assert report["results"][0]["status"] == status
    assert "private text" not in json.dumps(report)
    assert launch.call_count == 1


def test_bounds(bench):
    invoke, gate, launch = bench
    invoke("--parallel", "5", code=2)
    invoke("--runs", "0", code=2)
    gate.assert_not_called()
    launch.assert_not_called()


def test_reject_inherited_home_before_account_discovery(bench, monkeypatch):
    _, gate, launch = bench
    monkeypatch.setenv("CODEX_HOME", "other")
    with pytest.raises(SystemExit) as exc:
        cli._codex_command(["bench", "--model", "gpt-a", "--effort", "low"])
    assert exc.value.code == 1
    cli.CodexAccountSwitcher.assert_not_called()
    gate.assert_not_called()
    launch.assert_not_called()
