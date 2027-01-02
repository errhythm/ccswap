"""Sign in once on one machine and lend the login to your others.

The keeper is the only machine that stores renewable logins and the only one
that renews them. Other machines run ``ccswap keeper lease`` on it over SSH and
install what it prints. Codex refresh tokens are single use, so two machines
renewing copies of one login sign each other out; a lease carries no refresh
token, which leaves the borrower nothing to renew.

Only Codex and Grok logins are kept. Anthropic's and Google's terms restrict
other tools that hold Claude or Antigravity logins, so those stay out.

A login the keeper did not install is never overwritten unless asked, so
``codex login`` or a ccswap switch on a borrowing machine wins over the sync.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from ccswap import paths
from ccswap.codex_usage import CodexUsageError, fetch_codex_usage, refresh_codex_auth
from ccswap.exceptions import ClaudeSwitchError
from ccswap.fsutil import atomic_write_text
from ccswap.locking import FileLock

PROVIDERS = ("codex", "grok")
INTERVAL_S = 1800
_DAY = 86400
# Renew this long before expiry. Codex tokens last 10 days and Grok's 6 hours,
# so a borrower that cannot reach the keeper still has days, or hours, left.
_RENEW_LEFT = {"codex": 5 * _DAY, "grok": 3 * 3600}
# A failed renewal is tolerated while the token in hand is good for this long.
_MIN_LEFT = 600
_USAGE_TTL = 300
_STAY_BELOW = 80.0  # a borrower keeps its account until it is this used
_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,30}\Z")
_CREDENTIAL = "auth.json"
# A paid key in the environment must not stand in for a subscription login.
_API_KEYS = frozenset({
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "OPENAI_API_KEY",
    "CODEX_API_KEY", "XAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
})
# sshd runs commands with a bare PATH that misses the usual install locations.
_REMOTE_PATH = 'PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"'


class KeeperError(ClaudeSwitchError):
    """A keeper operation that could not be completed."""


def keeper_root() -> Path:
    return paths.get_backup_root() / "keeper"


def client_path() -> Path:
    return paths.get_backup_root() / "keeper-client.json"


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(value))


def _check_name(name: str) -> str:
    # Names become directory names and words in a remote shell command.
    if not _NAME.match(name):
        raise KeeperError("account names are lowercase letters, digits and hyphens")
    return name


def _credential_path(provider: str, name: str) -> Path:
    return keeper_root() / provider / _check_name(name) / _CREDENTIAL


def _account_lock(provider: str, name: str) -> FileLock:
    return FileLock(keeper_root() / f".{provider}-{name}.lock", timeout=90)


def accounts(provider: str) -> list[str]:
    base = keeper_root() / provider
    if not base.is_dir():
        return []
    return sorted(
        p.name for p in base.iterdir()
        if _NAME.match(p.name) and (p / _CREDENTIAL).is_file()
    )


def _load(provider: str, name: str) -> dict[str, Any]:
    document = _read_json(_credential_path(provider, name))
    if not isinstance(document, dict):
        raise KeeperError(f"{provider}/{name} has no readable login")
    return document


def _provider_env(**extra: str) -> dict[str, str]:
    return {**{k: v for k, v in os.environ.items() if k not in _API_KEYS}, **extra}


# --- the keeper's own logins -----------------------------------------------


def _jwt_expiry(token: object) -> float | None:
    import base64

    try:
        part = token.split(".")[1]  # type: ignore[attr-defined]
        claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        return float(claims["exp"])
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return None


def _expiry(provider: str, document: dict[str, Any]) -> float | None:
    """When the access token ends, or None for a login without an end date."""
    if provider == "codex":
        tokens = document.get("tokens")
        return _jwt_expiry(tokens.get("access_token")) if isinstance(tokens, dict) else None
    for entry in document.values():
        if isinstance(entry, dict) and entry.get("key"):
            return _jwt_expiry(entry["key"])
    return None


def renew(provider: str, name: str) -> bool:
    """Renew one login if it is close to expiry. True when it was renewed."""
    # The CLI can unwind on a signal. Join the worker with the account still
    # locked until the response to a spent refresh token is safely on disk.
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(_renew_account, provider, name).result()


def _renew_account(provider: str, name: str) -> bool:
    # Held across the request: a second renewal would spend the same token.
    with _account_lock(provider, name):
        path = _credential_path(provider, name)
        document = _load(provider, name)
        before = _expiry(provider, document)
        if before and before - time.time() > _RENEW_LEFT[provider]:
            return False
        if provider == "codex":
            try:
                document = refresh_codex_auth(document)
            except CodexUsageError as exc:
                raise KeeperError(f"{provider}/{name}: {exc}") from exc
            _write_json(path, document)
        else:
            # ccswap has no Grok client. Grok renews its own login on start when
            # the token ends inside this window, so ask with a very large one.
            try:
                subprocess.run(
                    ["grok", "models"], cwd=path.parent, timeout=60,
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    env=_provider_env(GROK_HOME=str(path.parent),
                                      GROK_AUTH_EARLY_INVALIDATION_SECS=str(30 * _DAY)),
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise KeeperError(f"{provider}/{name}: could not run grok") from exc
            document = _load(provider, name)
        after = _expiry(provider, document)
        if not after or (before and after <= before):
            raise KeeperError(f"{provider}/{name} did not renew")
        return True


def renew_all() -> tuple[list[str], list[str]]:
    """Renew what is due. Returns ``(renewed, problems)``."""
    renewed, problems = [], []
    for provider in _RENEW_LEFT:
        for name in accounts(provider):
            try:
                if renew(provider, name):
                    renewed.append(f"{provider}/{name}")
            except ClaudeSwitchError as exc:
                problems.append(str(exc))
    return renewed, problems


def _fetch_used(document: dict[str, Any]) -> float | None:
    usage = fetch_codex_usage(document)
    used = [usage[w]["pct"] for w in ("five_hour", "weekly") if isinstance(usage.get(w), dict)]
    return max((float(pct) for pct in used if pct is not None), default=None)


def used_percent(provider: str, name: str) -> float | None:
    """Percent used of the account's tightest window, or None when unknown."""
    if provider != "codex":
        return None
    cache = keeper_root() / provider / name / "usage.json"
    row = _read_json(cache)
    if isinstance(row, dict) and 0 <= time.time() - row.get("at", 0) < _USAGE_TTL:
        return row.get("used")
    try:
        used = _fetch_used(_load(provider, name))
    except (ClaudeSwitchError, CodexUsageError, urllib.error.URLError, OSError, KeyError, TypeError, ValueError):
        used = None
    _write_json(cache, {"used": used, "at": time.time()})
    return used


def _candidates(provider: str, current: str | None, prefer: str | None) -> list[str]:
    """The preferred account while it has room, else the current one, else the emptiest."""
    names = accounts(provider)
    if not names:
        raise KeeperError(f"no {provider} account is signed in on the keeper")
    if len(names) == 1:
        return names
    used = {name: used_percent(provider, name) for name in names}
    first = [name for name in (prefer, current)
             if name in used and (used[name] is None or used[name] < _STAY_BELOW)]
    # An unknown reading ranks between a fresh account and a nearly full one.
    ranked = sorted(names, key=lambda n: (50.0 if used[n] is None else used[n], n))
    return list(dict.fromkeys(first + ranked))


def choose(provider: str, current: str | None = None, prefer: str | None = None) -> str:
    return _candidates(provider, current, prefer)[0]


def lease(provider: str, current: str | None = None, prefer: str | None = None) -> dict[str, Any]:
    """What a borrower may hold for ``provider``."""
    candidates = _candidates(provider, current, prefer)
    for name in candidates[:-1]:
        try:
            return _lease_account(provider, name)
        except ClaudeSwitchError:
            continue
    return _lease_account(provider, candidates[-1])


def _lease_account(provider: str, name: str) -> dict[str, Any]:
    try:
        renew(provider, name)
    except ClaudeSwitchError:
        if (_expiry(provider, _load(provider, name)) or 0) - time.time() < _MIN_LEFT:
            raise
    document = _load(provider, name)
    expires_at = _expiry(provider, document)
    if expires_at is not None and expires_at <= time.time():
        raise KeeperError(f"{provider}/{name} has expired; sign it in again on the keeper")
    if provider == "codex":
        # Empty, not absent: Codex refuses to read a login without the field.
        login: dict[str, Any] = {**document, "OPENAI_API_KEY": None,
                 "tokens": {**document["tokens"], "refresh_token": ""}}
    else:
        login = {key: {k: v for k, v in entry.items() if k != "refresh_token"}
                 for key, entry in document.items() if isinstance(entry, dict)}
    return {"provider": provider, "account": name, "expires_at": expires_at, "login": login}


_LOGIN_COMMANDS = {
    "codex": (["codex", "login", "--device-auth"], "CODEX_HOME"),
    "grok": (["grok", "login", "--device-auth"], "GROK_HOME"),
}


def login(provider: str, name: str) -> None:
    """Run the provider's own sign-in and keep the result under ``name``."""
    target = _credential_path(provider, name)
    keeper_root().mkdir(mode=0o700, parents=True, exist_ok=True)
    argv, home_variable = _LOGIN_COMMANDS[provider]
    # A scratch home, so an abandoned sign-in leaves the saved login alone.
    with tempfile.TemporaryDirectory(dir=keeper_root(), prefix=".login-") as scratch:
        env = _provider_env(**{home_variable: scratch})
        if provider == "codex":
            atomic_write_text(Path(scratch) / "config.toml",
                              'forced_login_method = "chatgpt"\ncli_auth_credentials_store = "file"\n')
        try:
            code = subprocess.run(argv, env=env, cwd=scratch).returncode
        except OSError as exc:
            raise KeeperError(f"could not run {argv[0]}: {exc.strerror or exc}") from exc
        if code:
            raise KeeperError(f"{' '.join(argv)} failed (exit {code})")
        document = _read_json(Path(scratch) / _CREDENTIAL)
        if not isinstance(document, dict):
            raise KeeperError(f"{provider} finished without saving a login")
    with _account_lock(provider, name):
        _write_json(target, document)
        (keeper_root() / provider / name / "usage.json").unlink(missing_ok=True)


def remove(provider: str, name: str) -> None:
    if name not in accounts(provider):
        raise KeeperError(f"{provider}/{name} is not signed in on this keeper")
    with _account_lock(provider, name):
        shutil.rmtree(keeper_root() / provider / name)


def status_rows() -> list[dict[str, Any]]:
    return [
        {"provider": provider, "account": name, "used": used_percent(provider, name),
         "expires_at": _expiry(provider, _read_json(_credential_path(provider, name)) or {})}
        for provider in PROVIDERS for name in accounts(provider)
    ]


# --- a borrowing machine ---------------------------------------------------


def client_config() -> dict[str, Any] | None:
    config = _read_json(client_path())
    return config if isinstance(config, dict) and isinstance(config.get("providers"), dict) else None


def save_client(config: dict[str, Any]) -> None:
    _write_json(client_path(), config)


def client_lock() -> FileLock:
    # Longer than one SSH call, so a manual sync waits out the service's.
    return FileLock(paths.get_backup_root() / ".keeper-client.lock", timeout=150)


def connect(
    host: str,
    providers: list[str],
    prefer: dict[str, str],
    files: list[str],
    t3_favorites: bool = False,
) -> None:
    """Remember which keeper to use. ``local`` is this machine's own."""
    if not host or host.startswith("-") or any(c.isspace() for c in host):
        raise KeeperError("the keeper must be an SSH host name")
    with client_lock():
        known = client_config() or {"providers": {}}
        entries = {}
        for provider in providers:
            # Keep the mark: it is how the next sync knows the login is borrowed.
            entries[provider] = {k: v for k, v in known["providers"].get(provider, {}).items() if k != "prefer"}
            if provider in prefer:
                entries[provider]["prefer"] = _check_name(prefer[provider])
        bases = known.get("files") or {}
        # Another keeper's copy was never agreed on, so start from no base there.
        same_host = known.get("host") == host
        config: dict[str, Any] = {
            "host": host,
            "providers": entries,
            "files": {path: bases.get(path) if same_host else None for path in files},
        }
        if t3_favorites:
            config["t3_favorites"] = known.get("t3_favorites") if same_host and "t3_favorites" in known else None
        save_client(config)


def call_keeper(host: str, words: list[str], stdin: str = "") -> dict[str, Any]:
    """Run ``ccswap keeper WORDS`` on the keeper over SSH and parse its answer.

    ``words`` reach a remote shell, so callers pass only checked values.
    """
    try:
        result = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host,
             f"{_REMOTE_PATH} ccswap keeper {' '.join(words)}"],
            input=stdin, capture_output=True, encoding="utf-8", timeout=120,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise KeeperError(f"could not reach the keeper: {type(exc).__name__}") from exc
    if result.returncode:
        lines = result.stderr.strip().splitlines()
        raise KeeperError(f"keeper: {lines[-1] if lines else 'no answer'}")
    try:
        got = json.loads(result.stdout)
    except ValueError as exc:
        raise KeeperError("the keeper's answer was not JSON") from exc
    if not isinstance(got, dict):
        raise KeeperError("the keeper's answer was not an object")
    return got


def _fetch(host: str, provider: str, entry: dict[str, Any]) -> dict[str, Any]:
    current, prefer = entry.get("account"), entry.get("prefer")
    if host == "local":
        return lease(provider, current, prefer)
    words = ["lease", provider]
    for flag, value in (("--current", current), ("--prefer", prefer)):
        if value:
            words += [flag, _check_name(value)]
    got = call_keeper(host, words)
    if (got.get("provider") != provider or not isinstance(got.get("login"), dict)
            or not isinstance(got.get("account"), str)):
        raise KeeperError("the keeper's answer was not a lease")
    _check_name(got["account"])
    return got


def _target(provider: str) -> Path:
    if provider == "codex":
        from ccswap.codex import get_codex_home

        return get_codex_home() / "auth.json"
    return Path(os.path.expanduser(os.environ.get("GROK_HOME") or "~/.grok")) / "auth.json"


def _mark(provider: str, document: object) -> str | None:
    """Fingerprint of the token that identifies an installed login, if there is one."""
    if not isinstance(document, dict):
        return None
    if provider == "codex":
        found = [(document.get("tokens") or {}).get("access_token"), document.get("OPENAI_API_KEY")]
    else:
        found = [e.get("key") for e in document.values() if isinstance(e, dict)]
    found = [token for token in found if token]
    return hashlib.sha256("\n".join(found).encode()).hexdigest() if found else None


def _install(provider: str, login_document: dict[str, Any], mark: str | None, replace: bool) -> bool:
    """Write a borrowed login. False when it is already in place."""
    path = _target(provider)
    # The lock a ccswap switch holds.
    with FileLock(paths.get_backup_root() / ".lock"):
        existing = _read_json(path)
        if existing is None and path.exists() and not replace:
            raise KeeperError(f"{path} is unreadable; pass --replace to back it up and overwrite it")
        here = _mark(provider, existing)
        if here is not None and here == _mark(provider, login_document):
            return False
        if here is not None and here != mark and not replace:
            raise KeeperError("this machine has its own login; pass --replace to back it up and borrow instead")
        if path.exists() and here != mark:
            backup = path.with_name(f"{path.name}.before-keeper-{time.strftime('%Y%m%d-%H%M%S')}")
            shutil.copyfile(path, backup)
            backup.chmod(0o600)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _write_json(path, login_document)
        return True


def sync(providers: list[str] | None = None, replace: bool = False) -> tuple[list[str], list[str]]:
    """Borrow and install each configured login. Returns ``(done, problems)``."""
    done: list[str] = []
    problems: list[str] = []
    with client_lock():
        config = client_config()
        if config is None:
            raise KeeperError("this machine has no keeper; run `ccswap keeper connect HOST`")
        for provider in providers or list(config["providers"]):
            entry = config["providers"].get(provider)
            if entry is None:
                problems.append(f"{provider}: not borrowed here; add it with `ccswap keeper connect`")
                continue
            try:
                got = _fetch(config["host"], provider, entry)
                changed = _install(provider, got["login"], entry.get("mark"), replace)
            except (ClaudeSwitchError, OSError) as exc:
                problems.append(f"{provider}: {exc}")
                continue
            entry["account"] = got["account"]
            entry["mark"] = _mark(provider, got["login"])
            save_client(config)
            if provider == "codex":
                from ccswap import codex_daemon

                home, root = _target(provider).parent, paths.get_backup_root()
                if changed:
                    codex_daemon.reload_after_switch(home, root)
                else:
                    codex_daemon.retry_pending(home, root)
            done.append(f"{provider}: {got['account']} {'installed' if changed else 'already current'}")
    return done, problems


def run_once() -> tuple[list[str], list[str]]:
    """One pass of the service: renew what this machine keeps, sync what it shares."""
    from ccswap import keeper_files, keeper_t3

    renewed, problems = renew_all()
    done = [f"renewed {name}" for name in renewed]
    if client_config() is not None:
        for step in (sync, keeper_files.sync_files, keeper_t3.sync_t3_favorites):
            try:
                lines, failed = step()
            except ClaudeSwitchError as exc:
                lines, failed = [], [str(exc)]
            done += [line for line in lines if not line.endswith("already current")]
            problems += failed
    return done, problems
