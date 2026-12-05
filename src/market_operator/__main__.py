"""Module entry point: ``python -m market_operator`` is equivalent to ``mo``."""

from __future__ import annotations

import sys

from .cli import main

if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
