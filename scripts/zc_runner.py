#!/usr/bin/env python3
"""Production Market Operator v8.0 Clean-Map PURE5 Runner (`--mode paper | live`).

Runs the 5-stream 3-timeframe (`1D / 4H / 1H`) Zero-Clock Clean Liquidity Map core across
Crypto and RWA perpetuals with rotating file logs isolated under `runtime/zc` / `runtime/zc_paper`.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from market_operator import paths
from market_operator.exceptions import ConfigurationError, LockAcquisitionError
from market_operator.heartbeat import EXIT_LOCK_BUSY
from market_operator.zc_config import DEFAULT_ZC_CONFIG, load_zc_config
from market_operator.zc_runner import build_zc_runner

_LOG_MAX_BYTES = 5_000_000
_LOG_BACKUP_COUNT = 3
_EXIT_CONFIG_ERROR = 2


def _configure_logging(log_dir: Path) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [
        RotatingFileHandler(
            str(log_dir / "runner.log"),
            maxBytes=_LOG_MAX_BYTES,
            backupCount=_LOG_BACKUP_COUNT,
            encoding="utf-8",
        ),
    ]
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler(sys.stderr))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
    )


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Market Operator v8.0 Clean-Map PURE5 Runner")
    ap.add_argument("--config", default=str(DEFAULT_ZC_CONFIG), help="Path to config/zc_core.json")
    ap.add_argument("--mode", choices=("paper", "live"), required=True, help="Execution mode (fail-closed)")
    ap.add_argument("--profile", default=None, help="Risk profile name defined in config/zc_core.json")
    ap.add_argument("--secrets", default=None, help="Optional explicit secrets.env path")
    ap.add_argument("--once", action="store_true", help="Run startup + 1 scan cycle and exit")
    ap.add_argument("--json", action="store_true", help="Print final heartbeat snapshot as JSON")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    paths.soften_stdio()
    args = _build_parser().parse_args(argv)

    try:
        cfg = load_zc_config(args.config, profile=args.profile)
    except ConfigurationError as exc:
        print(f"[zc_runner] invalid config: {exc}", file=sys.stderr)
        return _EXIT_CONFIG_ERROR

    base_dir = str(cfg.runtime.state_dir).rstrip("/\\")
    log_dir = paths.resolve(base_dir if args.mode == "live" else f"{base_dir}_paper")
    _configure_logging(log_dir)

    runner = build_zc_runner(args.config, mode=args.mode, profile=args.profile, secrets_file=args.secrets)
    try:
        hb = runner.run_forever(max_steps=1 if args.once else None)
    except LockAcquisitionError as exc:
        print(f"[zc_runner] lock busy: {exc}", file=sys.stderr)
        return EXIT_LOCK_BUSY

    if args.json:
        print(json.dumps(hb, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
