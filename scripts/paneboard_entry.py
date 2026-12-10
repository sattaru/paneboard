"""PyInstaller entry point. paneboard/__main__.py uses a relative import, so a frozen app needs this absolute one."""
import sys

from paneboard.cli import main

if __name__ == "__main__":
    sys.exit(main())
