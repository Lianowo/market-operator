"""Minimal Production CLI for Market Operator v4.0 Penta-Core (`mo`)."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
import sys

from . import paths
from .dual_config import DEFAULT_DUAL_CONFIG
from .dual_runner import build_dual_runner
from .exceptions import LockAcquisitionError
from .heartbeat import EXIT_LOCK_BUSY, beat_age_seconds, classify, read_heartbeat


def main(argv: Sequence[str] | None = None) -> int:
    paths.soften_stdio()
    ap = argparse.ArgumentParser(prog="mo", description="Market Operator v4.0 Orthogonal Penta-Core CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="Run v4.0 Penta-Core runner (paper or live)")
    p_run.add_argument("--config", default=str(DEFAULT_DUAL_CONFIG))
    p_run.add_argument("--mode", choices=("paper", "live"), required=True)
    p_run.add_argument("--profile", default=None)
    p_run.add_argument("--once", action="store_true")
    p_run.add_argument("--json", action="store_true")

    p_st = sub.add_parser("status", help="Inspect live/paper heartbeat status")
    p_st.add_argument("--config", default=str(DEFAULT_DUAL_CONFIG))
    p_st.add_argument("--mode", choices=("paper", "live"), default="live")
    p_st.add_argument("--profile", default=None)
    p_st.add_argument("--json", action="store_true")

    args = ap.parse_args(argv)
    if args.cmd == "run":
        runner = build_dual_runner(args.config, mode=args.mode, profile=args.profile)
        try:
            hb = runner.run_forever(max_steps=1 if args.once else None)
        except LockAcquisitionError as exc:
            print(f"[mo] lock busy: {exc}", file=sys.stderr)
            return EXIT_LOCK_BUSY
        if args.json:
            print(json.dumps(hb, ensure_ascii=False, indent=2))
        return 0

    from .dual_config import load_dual_config
    cfg = load_dual_config(args.config, profile=args.profile)
    rdir = paths.resolve(cfg.runtime.live_dir if args.mode == "live" else cfg.runtime.paper_dir)
    hb = read_heartbeat(rdir / "heartbeat.json")
    age = beat_age_seconds(hb)
    health = classify(
        age,
        str(hb.get("status") or "") if hb else None,
        ok_s=float(cfg.runtime.supervisor_ok_seconds),
        stale_s=float(cfg.runtime.supervisor_stale_seconds),
    )
    out = {"health": health, "age_s": round(age, 1) if age is not None else None, "heartbeat": hb}
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(
            f"Market Operator v4.0 ({args.mode}/{hb.get('profile', cfg.profile)}) | "
            f"health={health} age={out['age_s']}s cash={hb.get('cash')}U eq={hb.get('equity')}U pos={hb.get('positions')}"
        )
    return 0 if health == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
