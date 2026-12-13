import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from ccswap import cli, paths
from ccswap.locking import FileLock


@pytest.fixture
def run(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(paths, "get_backup_root", lambda: tmp_path)
    monkeypatch.setattr(paths, "get_legacy_backup_root", lambda: tmp_path)
    monkeypatch.setattr(
        cli, "CodexAccountSwitcher", lambda **kw: pytest.fail("opened account")
    )

    def invoke(*args):
        cli._codex_command(["model", *args])
        out = capsys.readouterr().out
        return out.strip() if "--plain" in args else json.loads(out)

    return invoke


@pytest.fixture
def roots(run, tmp_path, monkeypatch):
    legacy = tmp_path / "legacy"
    target = tmp_path / "xdg" / "backup"
    legacy.mkdir()
    (legacy / "accounts.json").write_text("original")
    monkeypatch.setattr(paths, "get_backup_root", lambda: target)
    monkeypatch.setattr(paths, "get_legacy_backup_root", lambda: legacy)
    return legacy, target


def test_migrate_before_first_preference_lock(run, roots):
    legacy, target = roots
    assert run("list") == {}
    assert not target.exists()
    run("set", "default", "gpt-a", "medium")
    assert not legacy.exists()
    assert (target / "accounts.json").read_text() == "original"
    assert run("get")["model"] == "gpt-a"
    assert paths.migrate_legacy_backup_dir(target) is False


def test_active_migration_is_not_treated_as_interrupted(roots, monkeypatch):
    legacy, target = roots
    target.mkdir(parents=True)
    partial = target / "in-progress"
    partial.write_text("keep")
    flag = paths.migration_flag_for(target)
    flag.touch()
    acquire = FileLock.acquire
    with FileLock(flag.with_name(flag.name + ".lock")):
        monkeypatch.setattr(FileLock, "acquire", lambda self: acquire(self, timeout=0))
        with pytest.raises(SystemExit) as error:
            cli._codex_command(["model", "set", "review", "gpt-a", "medium"])
        assert error.value.code == 2
        assert partial.read_text() == "keep"
        assert flag.exists()
        assert (legacy / "accounts.json").read_text() == "original"


def test_concurrent_first_saves_preserve_backup_and_both_workloads(roots):
    legacy, target = roots
    start = Barrier(2, timeout=10)

    def save(name):
        start.wait()
        cli._codex_command(["model", "set", name, "gpt-a", "medium"])

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(save, ["build", "review"]))
    assert not legacy.exists()
    assert (target / "accounts.json").read_text() == "original"
    assert set(json.loads((target / "codex-models.json").read_text())) == {
        "build",
        "review",
    }
    assert not paths.migration_flag_for(target).exists()


@pytest.mark.parametrize(
    "args", [("set", "review", "gpt-a", "low"), ("unset", "review")]
)
def test_collision_does_not_create_lock_or_overwrite_accounts(run, roots, args):
    legacy, target = roots
    target.mkdir(parents=True)
    (target / "accounts.json").write_text("existing")
    with pytest.raises(SystemExit) as error:
        run(*args)
    assert error.value.code == 2
    assert (legacy / "accounts.json").read_text() == "original"
    assert (target / "accounts.json").read_text() == "existing"
    assert not list(target.glob("codex-models.*"))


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
