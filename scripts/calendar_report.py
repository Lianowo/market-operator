"""列出非加密(RWA)合约实际使用的交易时段日历与来源(只读,不联网下单)。

为什么需要:代码里不写固定标的——`config/sessions.json` 只按命名族(货币对形状、
`HKD` 后缀、`TW` 前缀)解析,未登记标的走 `weekday_only` 兜底。运维用本命令看
每个合约落到哪个日历、来源是 override/pattern/default,再把需要精确时段的标的
写进 `data/calendars/overrides.json`(运行数据,不改代码、不改仓库配置)。

用法:
  python scripts/calendar_report.py                  # 从交易所公开接口取全部 RWA 合约
  python scripts/calendar_report.py --symbols AUSDT,BUSDT
  python scripts/calendar_report.py --unassigned     # 只列落回兜底的标的
  python scripts/calendar_report.py --json
"""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Sequence
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from market_operator import sessions
from market_operator.bitget_live import BitgetLiveClient


def _rwa_symbols(symbols: str | None) -> list[str]:
    if symbols:
        return sorted({s.strip().upper() for s in symbols.split(",") if s.strip()})
    return BitgetLiveClient(None).rwa_symbols()


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--symbols",
        default=None,
        help="逗号分隔;缺省从交易所公开合约列表取全部 isRwa=YES",
    )
    ap.add_argument(
        "--unassigned",
        action="store_true",
        help="只输出 source=default(尚未登记)的标的",
    )
    ap.add_argument("--json", action="store_true")
    ap.add_argument(
        "--emit-assignments",
        metavar="CALENDAR",
        default=None,
        help="按给定日历批量生成 overrides.json 的 assignments 载荷(配合 --unassigned 只处理未登记标的)",
    )
    ap.add_argument(
        "--out",
        default=None,
        help="把 JSON 结果写到该文件(UTF-8,避免 PowerShell 重定向成 UTF-16)",
    )
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)

    syms = _rwa_symbols(args.symbols)
    rows = [sessions.describe(s) for s in syms]
    if args.unassigned:
        rows = [r for r in rows if r["source"] == "default"]
    payload: object = (
        {"assignments": {r["symbol"]: args.emit_assignments for r in rows}}
        if args.emit_assignments
        else rows
    )
    if args.json or args.emit_assignments:
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        if args.out:
            Path(args.out).write_text(text, encoding="utf-8")
            print(f"[out] n={len(rows)} -> {args.out}")
        else:
            print(text)
        return 0

    counts = Counter((r["calendar"], r["source"]) for r in rows)
    summary = ", ".join(f"{cal}:{src}={n}" for (cal, src), n in sorted(counts.items()))
    print(f"[rwa] n={len(rows)}  calendar/source={summary}")
    for r in rows:
        flag = "OPEN " if r["in_session"] else "CLOSED"
        print(f"  {flag} {r['symbol']:<16} {r['calendar']:<20} {r['source']}")
    if any(r["source"] == "default" for r in rows):
        print(
            "[hint] source=default 的标的按'工作日可交易'兜底;"
            "需要精确时段请写入 data/calendars/overrides.json 的 assignments。"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
