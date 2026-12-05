"""Production CLI for Market Operator (``mo``): v8.0 Zero-Clock Clean-Map PURE5 Core."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
import sys

from . import paths
from .exceptions import LockAcquisitionError
from .heartbeat import EXIT_LOCK_BUSY, OK
from .zc_config import DEFAULT_ZC_CONFIG, load_zc_config
from .zc_ledger import format_zc_backtest_summary, run_zc_historical_backtest
from .zc_runner import build_zc_runner, build_zc_status_snapshot, format_zc_status_text


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="mo", description="Market Operator v8.0 Clean-Map PURE5 CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", aliases=["zc-run"], help="Run v8.0 Clean-Map PURE5 runner (paper or live)")
    p_run.add_argument("--config", default=str(DEFAULT_ZC_CONFIG))
    p_run.add_argument("--mode", choices=("paper", "live"), required=True)
    p_run.add_argument("--profile", default=None)
    p_run.add_argument("--secrets", default=None)
    p_run.add_argument("--once", action="store_true")
    p_run.add_argument("--json", action="store_true")

    p_bt = sub.add_parser("backtest", aliases=["zc-backtest"], help="Run v8.0 Clean-Map PURE5 historical backtest")
    p_bt.add_argument("--config", default=str(DEFAULT_ZC_CONFIG))
    p_bt.add_argument("--profile", default=None)
    p_bt.add_argument("--equity", type=float, default=None)
    p_bt.add_argument("--cost-mult", type=float, default=1.0)
    p_bt.add_argument("--no-quality-gate", action="store_true")
    p_bt.add_argument("--no-cost-gate", action="store_true")
    p_bt.add_argument("--json", action="store_true")

    p_st = sub.add_parser("status", aliases=["zc-status"], help="Inspect v8.0 Clean-Map PURE5 runner heartbeat status")
    p_st.add_argument("--config", default=str(DEFAULT_ZC_CONFIG))
    p_st.add_argument("--mode", choices=("paper", "live"), default="live")
    p_st.add_argument("--profile", default=None)
    p_st.add_argument("--json", action="store_true")
    return ap


def _cmd_run(args: argparse.Namespace) -> int:
    runner = build_zc_runner(
        args.config,
        mode=args.mode,
        profile=args.profile,
        secrets_file=args.secrets,
    )
    try:
        hb = runner.run_forever(max_steps=1 if args.once else None)
    except LockAcquisitionError as exc:
        print(f"[mo run] lock busy: {exc}", file=sys.stderr)
        return EXIT_LOCK_BUSY
    if args.json:
        print(json.dumps(hb, ensure_ascii=False, indent=2))
    return 0


def _cmd_backtest(args: argparse.Namespace) -> int:
    cfg = load_zc_config(args.config, profile=args.profile)
    eq0 = float(cfg.runtime.paper_initial_equity if args.equity is None else args.equity)
    res = run_zc_historical_backtest(
        cfg=cfg,
        equity0=eq0,
        cost_mult=float(args.cost_mult),
        enforce_kline_quality=not bool(args.no_quality_gate),
        enforce_cost_gate=not bool(args.no_cost_gate),
    )
    if args.json:
        summary = {k: v for k, v in res.items() if k != "trades"}
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(format_zc_backtest_summary(res, equity0=eq0, cost_mult=float(args.cost_mult)))
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    snap = build_zc_status_snapshot(args.config, mode=args.mode, profile=args.profile)
    if args.json:
        print(json.dumps(snap, ensure_ascii=False, indent=2))
    else:
        print(format_zc_status_text(snap))
    return 0 if snap["health"] == OK else 1


def main(argv: Sequence[str] | None = None) -> int:
    paths.soften_stdio()
    args = _build_parser().parse_args(argv)
    if args.cmd in ("run", "zc-run"):
        return _cmd_run(args)
    if args.cmd in ("backtest", "zc-backtest"):
        return _cmd_backtest(args)
    return _cmd_status(args)


if __name__ == "__main__":
    raise SystemExit(main())
