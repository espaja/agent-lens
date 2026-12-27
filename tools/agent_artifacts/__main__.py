"""CLI entrypoint for `python3 -m tools.agent_artifacts`."""

from __future__ import annotations

import sys

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
