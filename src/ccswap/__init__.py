"""Multi-account and usage manager for Claude Code and Codex."""

__all__ = ["ClaudeAccountSwitcher", "__version__"]


def __getattr__(name: str):
    # Lazy so importing ccswap.providers does not pull in the 8.9k-line switcher.
    if name == "ClaudeAccountSwitcher":
        from ccswap.switcher import ClaudeAccountSwitcher

        return ClaudeAccountSwitcher
    # Lazy because the metadata scan adds ~20ms to every command, statusline included.
    if name in ("__version__", "USER_AGENT"):
        from importlib.metadata import version

        v = version("ccswap")
        globals().update(__version__=v, USER_AGENT=f"ccswap/{v}")
        return globals()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
