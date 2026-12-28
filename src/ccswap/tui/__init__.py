"""Textual-based interactive TUI for claude-swap.

Entry point for ``cswap tui`` (and bare ``cswap`` in an interactive
terminal). Heavy imports (textual, rich) stay inside :func:`run` so the
plain CLI paths — ``cswap list``, cron's ``cswap auto --once`` — never pay
for them.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ccswap.switcher import ClaudeAccountSwitcher


def run(
    switcher: "ClaudeAccountSwitcher", start: str = "dashboard", mouse: bool = True
) -> int:
    """Run the TUI over an existing switcher. Returns the process exit code.

    ``start="watch"`` (the ``cswap watch`` command) opens directly on the
    live watch page, stacked over the dashboard. ``start="auto"``
    (``ccswap tui --auto``) opens the Claude Code auto-switch view with the
    engine live. ``mouse=False`` (``--no-mouse``)
    leaves mouse capture off so the terminal can select text.
    """
    from ccswap.appearance import detect_terminal_background, drain_stdin
    from ccswap.tui.app import CswapApp

    # Sense the terminal background while we still own stdin in cooked mode
    # (Textual's driver starts inside app.run(mouse=mouse)). Always detect so cycling to
    # 'auto' works even when the initial theme is explicit. Both calls are
    # meant to fail safe on their own, but they're wrapped here too: a
    # detection bug must never crash the TUI launch.
    try:
        detected = detect_terminal_background()
    except Exception:
        detected = None
    app = CswapApp(switcher, start=start, detected=detected)
    # Drain any late OSC reply immediately before Textual's driver starts,
    # so it isn't reissued as keystrokes once the app takes over the terminal.
    try:
        drain_stdin()
    except Exception:
        pass
    try:
        app.run(mouse=mouse)
    finally:
        # Usage refreshes still in flight are abandoned; one that is saving
        # a renewed login is not, or the old token is spent and the new lost.
        def notice() -> None:
            print("Saving a renewed login before exiting…", file=sys.stderr, flush=True)

        if not app.finish_exit(notice):
            print(
                "Gave up waiting for a login renewal; if an account shows as "
                "signed out, log in to it again.",
                file=sys.stderr,
            )
    return app.return_code or 0
