"""CLI entry point for `python -m mattermost_mcp`."""

from __future__ import annotations

import sys

from .config import Config
from .server import serve


def main() -> int:
    try:
        config = Config.from_env()
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    serve(config)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
