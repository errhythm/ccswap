"""Entry point of the ``ccswap`` command and ``python -m ccswap``."""

import sys


def main() -> None:
    # Keep CLI imports out of the status line. Claude Code runs it on every render.
    if sys.argv[1:2] == ["statusline"]:
        from ccswap.statusline import main as statusline_main

        sys.exit(statusline_main())
    from ccswap.cli import main as cli_main

    cli_main()


if __name__ == "__main__":
    main()
