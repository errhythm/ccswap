import json

import pytest

from ccswap import cli, paths


@pytest.fixture
def run(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(paths, "get_backup_root", lambda: tmp_path)
    monkeypatch.setattr(
        cli, "CodexAccountSwitcher", lambda **kw: pytest.fail("opened account")
    )

    def invoke(*args):
        cli._codex_command(["model", *args])
        out = capsys.readouterr().out
        return out.strip() if "--plain" in args else json.loads(out)

    return invoke


def test_workload_override_and_fallback(run):
    assert run("list") == {}
    run("set", "default", "gpt-a", "low")
    run("set", "review", "gpt-b", "high")
    assert run("get", "review", "--plain") == "gpt-b high"
    run("set", "default", "gpt-c", "medium")
    assert run("get", "build") == {
        "source": "default",
        "model": "gpt-c",
        "effort": "medium",
    }
    assert run("get", "review")["source"] == "review"
    run("unset", "review")
    assert run("get", "review") == run("get")
    run("unset", "default")
    assert run("list") == {}


@pytest.mark.parametrize(
    "args",
    [
        ["get"],
        ["unset", "missing"],
        ["set", "a b", "gpt-a", "low"],
        ["set", "review", "a b", "low"],
        ["set", "review", "gpt-a", "unknown"],
    ],
)
def test_invalid_request(run, args):
    with pytest.raises(SystemExit) as error:
        run(*args)
    assert error.value.code == 2
    assert run("list") == {}


@pytest.mark.parametrize("broken", ["{", "[]", '{"review": {"model": "gpt-a"}}'])
def test_preserve_bad_file(run, tmp_path, broken):
    path = tmp_path / "codex-models.json"
    path.write_text(broken)
    with pytest.raises(SystemExit):
        run("set", "default", "gpt-a", "medium")
    assert path.read_text() == broken
