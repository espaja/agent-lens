"""Module entrypoint for `python3 -m lens_data.bounty`."""

from __future__ import annotations

import sys

from .engine import cli_main

if __name__ == "__main__":
    sys.exit(cli_main())
