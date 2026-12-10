#!/usr/bin/env python3
"""Source-checkout launcher: `python serve.py` starts Paneboard exactly as before the package move.
Data files (dock-data.local.json, calendars.local.json, jira.local.json, dock.log) stay next to this file
unless PANEBOARD_DATA_DIR or dataDir says otherwise. Installed copies use the `paneboard` command instead."""
import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from paneboard import config  # noqa: E402

config.CHECKOUT_MODE = True  # keep data files next to the checkout (read when paneboard.server is imported)

if __name__ == "__main__":
    from paneboard import server  # noqa: E402

    server.main()
