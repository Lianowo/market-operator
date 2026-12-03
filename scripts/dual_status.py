#!/usr/bin/env python3
"""Instant Health & Portfolio Dashboard CLI for Market Operator v4.0 Penta-Core."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
from pathlib import Path
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from market_operator import paths
from market_operator.dual_config import DEFAULT_DUAL_CONFIG, load_dual_config
from market_operator.heartbeat import beat_age_seconds, classify, read_heartbeat


def build_status_snapshot(
    config_path: str | Path = DEFAULT_DUAL_CONFIG,
    *,
    mode: str = "live",
    profile: str | None = None,
    runtime_dir: Path | None = None,
) -> dict[str, Any]:
    cfg = load_dual_config(config_path, profile=profile)
    rdir = Path(runtime_dir) if runtime_dir is not None else paths.resolve(
        cfg.runtime.live_dir if mode == "live" else cfg.runtime.paper_dir
    )
    hb = read_heartbeat(rdir / "heartbeat.json")
    age = beat_age_seconds(hb)
    health = classify(
        age,
        str(hb.get("status") or "") if hb else None,
        ok_s=float(cfg.runtime.supervisor_ok_seconds),
        stale_s=float(cfg.runtime.supervisor_stale_seconds),
    )
    return {
        "health": health,
        "age_s": round(age, 1) if age is not None else None,
        "runtime_dir": str(rdir),
        "heartbeat": hb,
    }


def format_status_text(snap: dict[str, Any]) -> str:
    hb = snap.get("heartbeat") or {}
    if not hb:
        return f"[Market Operator v4.0] health={snap['health']} (no heartbeat at {snap['runtime_dir']})"
    cash = float(hb.get("cash") or 0.0)
    eq = float(hb.get("equity") or 0.0)
    upnl = eq - cash
    lines = [
        f"=== Market Operator v4.0 ({hb.get('mode')}/{hb.get('profile')}) ===",
        f"Health   : {snap['health'].upper()} | status={hb.get('status')} | age={snap['age_s']}s | pid={hb.get('pid')} | step={hb.get('step_count')}",
        f"Updated  : {hb.get('saved_at_utc')}",
        f"Capital  : Cash={cash:.2f}U | Equity={eq:.2f}U | uPnL={upnl:+.2f}U | Peak={float(hb.get('peak_cash') or 0):.2f}U",
        f"Daily    : {hb.get('daily_utc_day') or '-'} | PnL={float(hb.get('daily_pnl_pct') or 0):+.2f}% | Halted={'YES' if hb.get('daily_halted') else 'NO'}",
        "",
        "Sleeves:",
    ]
    for sname, sdoc in (hb.get("sub_ledgers") or {}).items():
        lines.append(
            f"  - {sname:13s} | risk={float(sdoc.get('active_risk_frac') or 0)*100:4.2f}% "
            f"| pos={int(sdoc.get('positions') or 0)} | opens={int(sdoc.get('opens') or 0)} | closes={int(sdoc.get('closes') or 0)}"
        )
    pos_list = hb.get("positions_detail") or []
    lines.append("")
    lines.append(f"Open Positions ({len(pos_list)}):")
    if not pos_list:
        lines.append("  (none)")
    else:
        for p in pos_list:
            d = int(p.get("direction") or 1)
            ent = float(p.get("entry") or 0.0)
            mrk = float(p.get("mark") or ent)
            qty = float(p.get("qty") or 0.0)
            pnl_u = d * (mrk - ent) * qty
            lines.append(
                f"  - [{p.get('sub_ledger'):12s}] {p.get('symbol'):10s} {'LONG ' if d > 0 else 'SHORT'} "
                f"qty={qty:<7g} ent={ent:<9.5g} mrk={mrk:<9.5g} uPnL={pnl_u:+6.2f}U "
                f"SL={float(p.get('stop') or 0):<9.5g} TP={float(p.get('tp') or 0):<9.5g}"
            )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    paths.soften_stdio()
    ap = argparse.ArgumentParser(description="Market Operator v4.0 Status Dashboard")
    ap.add_argument("--config", default=str(DEFAULT_DUAL_CONFIG))
    ap.add_argument("--mode", choices=("paper", "live"), default="live")
    ap.add_argument("--profile", default=None)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    snap = build_status_snapshot(args.config, mode=args.mode, profile=args.profile)
    if args.json:
        print(json.dumps(snap, ensure_ascii=False, indent=2))
    else:
        print(format_status_text(snap))
    return 0 if snap["health"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
