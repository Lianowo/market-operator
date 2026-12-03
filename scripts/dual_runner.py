#!/usr/bin/env python3
"""Minimal Production Orthogonal Dual-Core Runner Entrypoint (`--mode paper | live`).

Runs two 100% independent 50/50 sub-ledgers (`kinetic` + `elastic`) on pure OHLC K-lines
across Crypto (4H Kinetic / 1H Elastic) + RWA Stocks/Commodities (2H), completely isolated
from legacy `runtime/live/`.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from market_operator.dual_config import DEFAULT_DUAL_CONFIG
from market_operator.dual_runner import build_dual_runner
from market_operator.exceptions import LockAcquisitionError
from market_operator.heartbeat import EXIT_LOCK_BUSY
from market_operator.paths import soften_stdio


def main(argv: Sequence[str] | None = None) -> int:
    soften_stdio()
    log_dir = ROOT / "runtime" / "dual"
    log_dir.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [
        RotatingFileHandler(str(log_dir / "runner.log"), maxBytes=5_000_000, backupCount=3, encoding="utf-8"),
    ]
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler(sys.stderr))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
    )
    ap = argparse.ArgumentParser(description="Market Operator v4.0 Unified-Collateral Orthogonal Penta-Core Runner")
    ap.add_argument("--config", default=str(DEFAULT_DUAL_CONFIG), help="Path to config/dual_core.json")
    ap.add_argument("--mode", choices=("paper", "live"), required=True, help="Execution mode (fail-closed)")
    ap.add_argument(
        "--profile",
        default=None,
        choices=("steady", "conservative", "growth", "small_account", "small_account_turbo", "high_wr", "small_account_hiwr"),
        help="Risk & architecture profile override",
    )
    ap.add_argument("--secrets", default=None, help="Optional explicit secrets.env path")
    ap.add_argument("--once", action="store_true", help="Run startup + 1 scan cycle and exit")
    ap.add_argument("--json", action="store_true", help="Print final heartbeat snapshot as JSON")
    args = ap.parse_args(argv)

    runner = build_dual_runner(args.config, mode=args.mode, profile=args.profile, secrets_file=args.secrets)
    try:
        hb = runner.run_forever(max_steps=1 if args.once else None)
    except LockAcquisitionError as exc:
        print(f"[dual_core] lock busy: {exc}", file=sys.stderr)
        return EXIT_LOCK_BUSY

    if args.json:
        print(json.dumps(hb, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
