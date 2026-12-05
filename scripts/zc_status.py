#!/usr/bin/env python3
"""Instant Health & Portfolio Dashboard CLI for Market Operator v8.0 Clean-Map PURE5."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from market_operator import paths
from market_operator.heartbeat import OK
from market_operator.zc_config import DEFAULT_ZC_CONFIG
from market_operator.zc_runner import build_zc_status_snapshot, format_zc_status_text


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Market Operator v8.0 Clean-Map PURE5 Status Dashboard")
    ap.add_argument("--config", default=str(DEFAULT_ZC_CONFIG))
    ap.add_argument("--mode", choices=("paper", "live"), default="live")
    ap.add_argument("--profile", default=None)
    ap.add_argument("--json", action="store_true")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    paths.soften_stdio()
    args = _build_parser().parse_args(argv)

    snap = build_zc_status_snapshot(args.config, mode=args.mode, profile=args.profile)
    if args.json:
        print(json.dumps(snap, ensure_ascii=False, indent=2))
    else:
        print(format_zc_status_text(snap))
    return 0 if snap["health"] == OK else 1


__all__ = [
    "build_zc_status_snapshot",
    "format_zc_status_text",
    "main",
]

if __name__ == "__main__":
    raise SystemExit(main())
