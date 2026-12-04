"""``ccswap.__version__`` is read lazily: the metadata scan costs ~20ms per command."""

import subprocess
import sys

import ccswap


def test_cli_and_statusline_imports_skip_metadata_scan():
    code = (
        "import sys, ccswap.cli, ccswap.statusline\n"
        "assert 'importlib.metadata' not in sys.modules"
    )
    subprocess.run([sys.executable, "-c", code], check=True)


def test_building_the_parser_skips_metadata_scan():
    code = (
        "import sys\n"
        "from ccswap.cli import main\n"
        "sys.argv = ['ccswap', '--help']\n"
        "try: main()\n"
        "except SystemExit: pass\n"
        "assert 'importlib.metadata' not in sys.modules"
    )
    subprocess.run([sys.executable, "-c", code], check=True, stdout=subprocess.DEVNULL)


def test_version_flag_still_prints_version():
    out = subprocess.run(
        [sys.executable, "-m", "ccswap", "--version"], check=True, capture_output=True, text=True
    ).stdout
    assert out.strip() == f"ccswap {ccswap.__version__}"


def test_version_and_user_agent_resolve_on_access():
    assert ccswap.USER_AGENT == f"ccswap/{ccswap.__version__}"
