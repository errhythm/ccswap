"""Tests for the directory → account mapping store (ccswap.mappings)."""

from __future__ import annotations

import unicodedata
from pathlib import Path

import pytest

from ccswap.mappings import MappingStore, normalize_path


def test_set_then_get_exact(tmp_path: Path):
    backup = tmp_path / "backup"
    repo = tmp_path / "work" / "app"
    repo.mkdir(parents=True)
    store = MappingStore(backup)

    store.set(repo, "work@co.com", "org-1")

    entry = store.get(repo)
    assert entry is not None
    assert entry["email"] == "work@co.com"
    assert entry["organizationUuid"] == "org-1"
    assert entry["added"]  # timestamp present


def test_get_missing_returns_none(tmp_path: Path):
    store = MappingStore(tmp_path / "backup")
    assert store.get(tmp_path / "nope") is None


def test_resolve_exact_dir(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    store = MappingStore(tmp_path / "backup")
    store.set(repo, "a@x.com", "")

    match = store.resolve(repo)
    assert match is not None
    assert match[0] == normalize_path(repo)
    assert match[1]["email"] == "a@x.com"


def test_resolve_nested_subdir_inherits(tmp_path: Path):
    repo = tmp_path / "repo"
    sub = repo / "src" / "deep"
    sub.mkdir(parents=True)
    store = MappingStore(tmp_path / "backup")
    store.set(repo, "a@x.com", "")

    match = store.resolve(sub)
    assert match is not None
    assert match[1]["email"] == "a@x.com"


def test_resolve_longest_ancestor_wins(tmp_path: Path):
    outer = tmp_path / "work"
    inner = outer / "client"
    cwd = inner / "src"
    cwd.mkdir(parents=True)
    store = MappingStore(tmp_path / "backup")
    store.set(outer, "outer@x.com", "")
    store.set(inner, "inner@x.com", "")

    match = store.resolve(cwd)
    assert match is not None
    assert match[1]["email"] == "inner@x.com"


def test_resolve_sibling_prefix_does_not_match(tmp_path: Path):
    mapped = tmp_path / "foo" / "bar"
    sibling = tmp_path / "foo" / "barbaz"
    mapped.mkdir(parents=True)
    sibling.mkdir(parents=True)
    store = MappingStore(tmp_path / "backup")
    store.set(mapped, "a@x.com", "")

    assert store.resolve(sibling) is None


def test_resolve_unmapped_returns_none(tmp_path: Path):
    store = MappingStore(tmp_path / "backup")
    store.set(tmp_path / "a", "a@x.com", "")
    other = tmp_path / "b"
    other.mkdir()
    assert store.resolve(other) is None


def test_remove(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    store = MappingStore(tmp_path / "backup")
    store.set(repo, "a@x.com", "")

    assert store.remove(repo) is True
    assert store.get(repo) is None
    assert store.remove(repo) is False  # already gone


def test_set_overwrites_same_key(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    store = MappingStore(tmp_path / "backup")
    store.set(repo, "a@x.com", "")
    store.set(repo, "b@x.com", "org-9")

    entry = store.get(repo)
    assert entry["email"] == "b@x.com"
    assert entry["organizationUuid"] == "org-9"
    assert len(store.all()) == 1


@pytest.mark.parametrize(
    ("on_disk", "typed"),
    [
        ("Work", "work"),
        (unicodedata.normalize("NFC", "Büro"), unicodedata.normalize("NFD", "Büro")),
    ],
    ids=["case", "unicode"],
)
def test_other_spelling_of_the_same_directory(tmp_path: Path, on_disk: str, typed: str):
    """macOS opens a directory under a spelling its name does not have, and
    os.getcwd() then reports the name on disk instead of the typed one."""
    (tmp_path / on_disk / "app").mkdir(parents=True)
    if not (tmp_path / typed).exists():
        pytest.skip("this file system tells the two spellings apart")
    store = MappingStore(tmp_path / "backup")
    store.set(tmp_path / typed, "a@x.com", "")

    match = store.resolve(tmp_path / on_disk / "app")
    assert match is not None
    assert match[1]["email"] == "a@x.com"

    store.set(tmp_path / on_disk, "b@x.com", "")
    assert [entry["email"] for entry in store.all().values()] == ["b@x.com"]
    assert store.get(tmp_path / typed)["email"] == "b@x.com"

    assert store.remove(tmp_path / on_disk) is True
    assert store.all() == {}


def test_directories_that_differ_only_in_case_stay_apart(tmp_path: Path):
    (tmp_path / "Work").mkdir()
    if (tmp_path / "work").exists():
        pytest.skip("this file system ignores case")
    (tmp_path / "work").mkdir()
    store = MappingStore(tmp_path / "backup")
    store.set(tmp_path / "Work", "a@x.com", "")

    assert store.resolve(tmp_path / "work") is None
    assert store.remove(tmp_path / "work") is False


def test_prune_account(tmp_path: Path):
    a = tmp_path / "a"
    b = tmp_path / "b"
    c = tmp_path / "c"
    for d in (a, b, c):
        d.mkdir()
    store = MappingStore(tmp_path / "backup")
    store.set(a, "work@x.com", "org-1")
    store.set(b, "work@x.com", "org-1")
    store.set(c, "personal@x.com", "")

    removed = store.prune_account("work@x.com", "org-1")

    assert removed == 2
    assert store.get(a) is None
    assert store.get(b) is None
    assert store.get(c) is not None


def test_load_missing_file_is_empty(tmp_path: Path):
    store = MappingStore(tmp_path / "backup")
    assert store.load() == {}
    assert store.all() == {}
    assert store.resolve(tmp_path) is None


def test_load_corrupt_file_is_empty(tmp_path: Path):
    backup = tmp_path / "backup"
    backup.mkdir()
    (backup / "mappings.json").write_text("{ not json", encoding="utf-8")
    store = MappingStore(backup)
    assert store.load() == {}


def test_normalize_path_expands_and_resolves(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    # Relative + trailing slash + "." segment all collapse to one key.
    a = normalize_path(repo)
    b = normalize_path(str(repo) + "/")
    c = normalize_path(repo / "." )
    assert a == b == c


def test_persisted_schema(tmp_path: Path):
    import json
    backup = tmp_path / "backup"
    repo = tmp_path / "repo"
    repo.mkdir()
    store = MappingStore(backup)
    store.set(repo, "a@x.com", "org-1")

    data = json.loads((backup / "mappings.json").read_text())
    assert data["schemaVersion"] == 1
    assert normalize_path(repo) in data["mappings"]


def test_normalize_path_applies_normcase(monkeypatch, tmp_path: Path):
    """normalize_path runs paths through os.path.normcase (Windows case-fold)."""
    import ccswap.mappings as m

    calls = []

    def fake_normcase(s):
        calls.append(s)
        return s.lower()

    monkeypatch.setattr(m.os.path, "normcase", fake_normcase)
    repo = tmp_path / "Repo"
    repo.mkdir()

    key = m.normalize_path(repo)

    assert calls, "normalize_path did not call os.path.normcase"
    assert key == key.lower(), "normcase result was not applied to the key"


def test_write_interrupted_mid_write_leaves_no_temp(tmp_path: Path, monkeypatch):
    """A Ctrl-C mid-write is not an OSError; the temp must still be removed.
    Injected at fsync, the one call in the sequence only the writer makes."""
    import pytest

    store = MappingStore(tmp_path / "backup")
    store._write({"seed": {}})

    def interrupt(fd):
        raise KeyboardInterrupt

    monkeypatch.setattr("ccswap.fsutil.os.fsync", interrupt)
    with pytest.raises(KeyboardInterrupt):
        store._write({})
    assert not list(store.path.parent.glob("*.tmp"))
    # The previous content survived the interrupted write.
    assert '"seed"' in store.path.read_text(encoding="utf-8")


# --- several accounts per path (fallback list) ---


def test_set_accounts_and_old_single_entry_both_load(tmp_path: Path):
    from ccswap.mappings import entry_accounts

    store = MappingStore(tmp_path / "backup")
    store.set_accounts(tmp_path, [("a@x.com", "o1"), ("b@x.com", ""), ("a@x.com", "o1")])
    entry = store.get(tmp_path)
    assert entry_accounts(entry) == [("a@x.com", "o1"), ("b@x.com", "")]
    assert entry["email"] == "a@x.com"  # first choice mirrored for older readers
    # A pre-feature file has no "accounts" key and must keep loading.
    assert entry_accounts({"email": "old@x.com", "organizationUuid": None}) == [("old@x.com", "")]


def test_add_appends_without_duplicates(tmp_path: Path):
    from ccswap.mappings import entry_accounts

    store = MappingStore(tmp_path / "backup")
    store.set(tmp_path, "a@x.com", "")
    store.set_accounts(tmp_path, [("a@x.com", ""), ("b@x.com", ""), ("b@x.com", "")])
    assert entry_accounts(store.get(tmp_path)) == [("a@x.com", ""), ("b@x.com", "")]


def test_prune_account_keeps_other_fallbacks(tmp_path: Path):
    from ccswap.mappings import entry_accounts

    store = MappingStore(tmp_path / "backup")
    store.set_accounts(tmp_path, [("a@x.com", ""), ("b@x.com", "")])
    assert store.prune_account("a@x.com", "") == 1
    assert entry_accounts(store.get(tmp_path)) == [("b@x.com", "")]
    store.prune_account("b@x.com", "")
    assert store.get(tmp_path) is None


class TestPickMappedSlot:
    def _sw(self, tmp_path, usage, switchable=("1", "4")):
        from unittest.mock import MagicMock

        sw = MagicMock()
        sw.backup_dir = tmp_path
        sw.switchable_account_numbers.return_value = list(switchable)
        sw.usage_entries_by_account.return_value = {
            n: MagicMock(decision_value=lambda u=u: u) for n, u in usage.items()
        }
        return sw

    @staticmethod
    def _u(five):
        return {"five_hour": {"pct": five, "resets_at": None}}

    def test_first_under_the_line_wins(self, tmp_path):
        from ccswap.session import pick_mapped_slot

        sw = self._sw(tmp_path, {"4": self._u(10), "1": self._u(5)})
        assert pick_mapped_slot(sw, ["4", "1"]) == ("4", None)
        sw.usage_entries_by_account.assert_called_once_with(fetch=set())  # cached only

    def test_skips_a_login_that_needs_reauth(self, tmp_path):
        from ccswap.session import pick_mapped_slot
        from ccswap.json_output import USAGE_TOKEN_EXPIRED

        sw = self._sw(tmp_path, {"4": "relogin-required", "1": self._u(5)})
        assert pick_mapped_slot(sw, ["4", "1"])[0] == "1"
        sw = self._sw(tmp_path, {"4": USAGE_TOKEN_EXPIRED, "1": self._u(5)})
        assert pick_mapped_slot(sw, ["4", "1"]) == ("4", None)  # expired still refreshes

    def test_an_api_key_account_runs_only_when_the_list_holds_no_other(self, tmp_path):
        from ccswap.session import pick_mapped_slot

        sw = self._sw(
            tmp_path, {"4": "relogin-required"}, switchable=("1", "3", "4")
        )
        sw.account_kind_for.side_effect = lambda n: "oauth" if n == "4" else "api_key"
        slot, why = pick_mapped_slot(sw, ["1", "4"])
        assert slot == "4" and "API-key account" in why
        assert pick_mapped_slot(sw, ["1", "3"]) == ("1", None)
        assert pick_mapped_slot(sw, ["1"]) == ("1", None)

    def test_skips_an_api_key_account_billed_by_use(self, tmp_path):
        from ccswap.session import pick_mapped_slot

        sw = self._sw(tmp_path, {"4": self._u(99), "2": self._u(5)}, switchable=("1", "2", "4"))
        sw.account_kind_for.side_effect = lambda n: "api_key" if n == "1" else "oauth"
        assert pick_mapped_slot(sw, ["4", "1", "2"])[0] == "2"

    def test_falls_back_when_first_is_over(self, tmp_path):
        from ccswap.session import pick_mapped_slot

        sw = self._sw(tmp_path, {"4": self._u(99), "1": self._u(50)})
        slot, why = pick_mapped_slot(sw, ["4", "1"])
        assert slot == "1" and "4" in why

    def test_most_headroom_when_all_over(self, tmp_path):
        from ccswap.session import pick_mapped_slot

        sw = self._sw(
            tmp_path,
            {"4": self._u(100), "1": self._u(95), "2": self._u(97)},
            switchable=("1", "2", "4"),
        )
        slot, why = pick_mapped_slot(sw, ["4", "2", "1"])
        assert slot == "1" and "most headroom" in why

    def test_unknown_usage_keeps_first(self, tmp_path):
        from ccswap.session import pick_mapped_slot

        sw = self._sw(tmp_path, {"4": None, "1": None})
        assert pick_mapped_slot(sw, ["4", "1"]) == ("4", None)

    def test_disabled_first_is_skipped(self, tmp_path):
        from ccswap.session import pick_mapped_slot

        sw = self._sw(tmp_path, {"1": self._u(5)}, switchable=("1",))
        assert pick_mapped_slot(sw, ["4", "1"])[0] == "1"


def test_run_launches_the_first_mapped_account_when_the_picker_fails(tmp_path, monkeypatch):
    from unittest.mock import MagicMock

    from ccswap import session
    from ccswap.switcher import ClaudeAccountSwitcher

    sw = MagicMock(spec=ClaudeAccountSwitcher)
    sw.backup_dir = tmp_path / "backup"
    sw._logger = MagicMock()
    sw._get_sequence_data_migrated.return_value = {}
    sw._find_account_slot.side_effect = lambda seq, email, org: {"a@x.com": "4", "b@x.com": "1"}[email]
    MappingStore(sw.backup_dir).set_accounts(tmp_path, [("a@x.com", ""), ("b@x.com", "")])
    monkeypatch.setattr(session, "pick_mapped_slot", MagicMock(side_effect=OSError("keychain")))
    assert ClaudeAccountSwitcher.account_for_directory(sw, tmp_path) == ("4", "a@x.com", "")
